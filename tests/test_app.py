"""Flask 页面/API 测试：覆盖网页演示里的关键操作。"""

import json
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tape_library.app import create_app


@pytest.fixture()
def client():
    with tempfile.TemporaryDirectory() as tmp:
        data_dir = Path(tmp) / "data"
        app = create_app(data_dir)
        app.config.update(TESTING=True, SEED_DEMO=True, DEMO_MODE=True)
        client = app.test_client()
        yield client, app


def test_pages_render(client):
    c, _ = client
    for url in ("/", "/demo", "/tapes/TAPE-0002", "/tapes/UNKNOWN-TAPE"):
        resp = c.get(url)
        assert resp.status_code == 200, url
    assert "TAPE-0002".encode() in c.get("/tapes/TAPE-0002").data


def test_api_lookup_and_place(client):
    c, _ = client
    resp = c.get("/api/tapes/TAPE-0002")
    assert resp.status_code == 200
    assert resp.json["tape"]["shelf"] == "A-04-03"

    resp = c.post("/api/tapes/place", json={"barcode": "TAPE-0006", "shelf": "E-02-01", "operator": "值班员"})
    assert resp.status_code == 200, resp.json
    resp = c.get("/api/tapes/TAPE-0006")
    assert resp.json["tape"]["shelf"] == "E-02-01"

    resp = c.post("/api/tapes/place", json={"barcode": "TAPE-0006", "shelf": ""})
    assert resp.status_code == 400
    assert "库位" in resp.json["error"]


def test_api_retire_terminal(client):
    c, _ = client
    resp = c.post("/api/tapes/retire", json={"barcode": "TAPE-0005", "note": "介质老化"})
    assert resp.status_code == 200
    resp = c.post("/api/tapes/place", json={"barcode": "TAPE-0005", "shelf": "A-01-01"})
    assert resp.status_code == 400
    assert "退役" in resp.json["error"]
    resp = c.post("/api/tapes/retire", json={"barcode": "NOT-IN-CATALOG"})
    assert resp.status_code == 400


def test_api_segments_and_merge(client):
    c, app = client
    segments = c.get("/api/segments").json
    assert len(segments["segments"]) == 4
    assert len(segments["pairs"]) == 3

    left, right = segments["pairs"][0]["left"], segments["pairs"][0]["right"]
    resp = c.post("/api/segments/merge", json={"left": left, "right": right})
    assert resp.status_code == 200, resp.json
    assert resp.json["result"]["dropped_count"] > 0
    resp = c.get("/api/tapes/TAPE-0003")
    assert resp.json["tape"]["shelf"] == "C-02-03"

    # 不相邻的拦截
    segments = c.get("/api/segments").json
    resp = c.post("/api/segments/merge", json={"left": segments["segments"][0]["id"], "right": segments["segments"][2]["id"]})
    assert resp.status_code == 400


def test_api_merge_failure_returns_409_and_keeps_segments(client):
    c, app = client
    segments = c.get("/api/segments").json
    left, right = segments["pairs"][0]["left"], segments["pairs"][0]["right"]
    before = [s["id"] for s in segments["segments"]]
    c.post("/api/tapes/place", json={"barcode": "TAPE-0006", "shelf": "E-02-01"})
    resp = c.post("/api/segments/merge", json={"left": left, "right": right, "simulate_failure": True})
    assert resp.status_code == 409
    assert resp.json["merge_failed"] is True
    after = [s["id"] for s in c.get("/api/segments").json["segments"]]
    assert after == before
    assert c.get("/api/tapes/TAPE-0006").json["tape"]["shelf"] == "E-02-01"


def test_api_inventory_flow(client):
    c, app = client
    resp = c.post("/api/inventories", json={"operator": "值班员"})
    assert resp.status_code == 200, resp.json
    inv_id = resp.json["inventory"]["id"]
    assert resp.json["url"].endswith(inv_id)

    page = c.get(f"/inventories/{inv_id}")
    assert page.status_code == 200

    # 开始盘点后移架不影响开始目录
    c.post("/api/tapes/place", json={"barcode": "TAPE-0003", "shelf": "C-09-09"})
    lookup = c.get(f"/api/inventories/{inv_id}/lookup/TAPE-0003")
    assert lookup.json["snapshot_shelf"] == "C-02-03"
    assert lookup.json["current"]["shelf"] == "C-09-09"

    check = c.post(f"/api/inventories/{inv_id}/check", json={"barcode": "TAPE-0003", "found": True})
    assert check.json["record"]["result"] == "relocated"

    # 盘点中归并：段文件回收，但开始目录仍可从保护的硬链接读取
    pairs = c.get("/api/segments").json["pairs"]
    resp = c.post("/api/segments/merge", json={"left": pairs[0]["left"], "right": pairs[0]["right"]})
    assert resp.status_code == 200
    assert resp.json["result"]["reclaimed"]

    resp = c.post(f"/api/inventories/{inv_id}/close")
    assert resp.status_code == 200

    resp = c.post(f"/api/inventories/{inv_id}/check", json={"barcode": "TAPE-0001", "found": True})
    assert resp.status_code == 400


def test_api_inventory_lookup_after_close_404(client):
    c, app = client
    inv_id = c.post("/api/inventories", json={"operator": "值班员"}).json["inventory"]["id"]
    c.post(f"/api/inventories/{inv_id}/close")
    resp = c.get(f"/api/inventories/{inv_id}/lookup/TAPE-0001")
    assert resp.status_code == 404


def test_api_unknown_inventory_404(client):
    c, _ = client
    assert c.get("/inventories/inv-bogus").status_code == 404
    assert c.get("/api/inventories/inv-bogus").status_code == 404


def test_demo_reset(client):
    c, app = client
    c.post("/api/tapes/place", json={"barcode": "TAPE-0006", "shelf": "ZZ-01"})
    assert c.get("/api/tapes/TAPE-0006").json["tape"]["shelf"] == "ZZ-01"
    resp = c.post("/api/demo/reset")
    assert resp.status_code == 200
    assert c.get("/api/tapes/TAPE-0006").json["tape"]["shelf"] == "E-01-01"
    assert c.get("/api/summary").json["summary"]["segment_count"] == 4


def test_api_relabel_flow(client):
    c, _ = client
    # 查带页包含换标入口
    page = c.get("/tapes/TAPE-0002")
    assert b'relabel-form' in page.data
    assert "提交换标".encode() in page.data

    resp = c.post("/api/tapes/relabel", json={
        "old_barcode": "TAPE-0002", "new_barcode": "TAPE-9002",
        "operator": "值班员", "note": "标签破损",
    })
    assert resp.status_code == 200, resp.json
    entry = resp.json["entry"]
    assert entry["type"] == "relabel"
    assert entry["new_barcode"] == "TAPE-9002"
    assert entry["shelf"] == "A-04-03"  # 沿用提交时库位
    assert resp.json["redirect"].endswith("/tapes/TAPE-9002")

    # 旧号停用，页面显示换标去向
    old = c.get("/api/tapes/TAPE-0002").json["tape"]
    assert old["status"] == "relabeled"
    assert old["replaced_by"] == "TAPE-9002"
    old_page = c.get("/tapes/TAPE-0002")
    assert b'relabeled' in old_page.data
    assert b'TAPE-9002' in old_page.data

    # 新号在架接管，且不能再被当作"从未登记"使用
    new = c.get("/api/tapes/TAPE-9002").json["tape"]
    assert new["status"] == "placed"
    assert new["shelf"] == "A-04-03"
    again = c.post("/api/tapes/relabel", json={"old_barcode": "TAPE-0003", "new_barcode": "TAPE-9002"})
    assert again.status_code == 400

    # 旧号拒绝移架与退役
    assert c.post("/api/tapes/place", json={"barcode": "TAPE-0002", "shelf": "Z-01-01"}).status_code == 400
    assert c.post("/api/tapes/retire", json={"barcode": "TAPE-0002"}).status_code == 400


def test_api_relabel_validation_errors(client):
    c, _ = client
    # 旧号不存在
    r = c.post("/api/tapes/relabel", json={"old_barcode": "NOPE", "new_barcode": "TAPE-9001"})
    assert r.status_code == 400
    # 退役磁带不能换标
    r = c.post("/api/tapes/relabel", json={"old_barcode": "TAPE-0013", "new_barcode": "TAPE-9001"})
    assert r.status_code == 400
    # 新号已登记
    r = c.post("/api/tapes/relabel", json={"old_barcode": "TAPE-0001", "new_barcode": "TAPE-0002"})
    assert r.status_code == 400
    # 空条码
    r = c.post("/api/tapes/relabel", json={"old_barcode": "", "new_barcode": ""})
    assert r.status_code == 400


def test_api_relabel_failure_returns_409_and_keeps_catalog(client):
    c, _ = client
    before = c.get("/api/segments").json["segments"]
    summary_before = c.get("/api/summary").json["summary"]
    r = c.post("/api/tapes/relabel", json={
        "old_barcode": "TAPE-0002", "new_barcode": "TAPE-9002", "simulate_failure": True,
    })
    assert r.status_code == 409
    assert r.json["relabel_failed"] is True
    # 原目录照旧：段清单、记录数、旧号状态都不变
    after = c.get("/api/segments").json["segments"]
    assert [s["id"] for s in after] == [s["id"] for s in before]
    summary_after = c.get("/api/summary").json["summary"]
    assert summary_after["record_count"] == summary_before["record_count"]
    assert c.get("/api/tapes/TAPE-0002").json["tape"]["status"] == "placed"
    assert c.get("/api/tapes/TAPE-9002").status_code == 404


def test_api_relabel_interacts_with_inventory(client):
    c, _ = client
    # 换标后新开的盘点只把新号计为在架
    c.post("/api/tapes/relabel", json={"old_barcode": "TAPE-0003", "new_barcode": "TAPE-9003"})
    inv_id = c.post("/api/inventories", json={"operator": "值班员"}).json["inventory"]["id"]
    progress = c.get(f"/api/inventories/{inv_id}").json
    barcodes = {row["barcode"] for row in progress["expected"]}
    assert "TAPE-9003" in barcodes
    assert "TAPE-0003" not in barcodes

    # 已开始的盘点期间换标：旧号仍按快照库位查带，扫描记为 relabeled_since
    inv2 = c.post("/api/inventories", json={"operator": "值班员"}).json["inventory"]["id"]
    c.post("/api/tapes/relabel", json={"old_barcode": "TAPE-0005", "new_barcode": "TAPE-9005"})
    lookup = c.get(f"/api/inventories/{inv2}/lookup/TAPE-0005").json
    assert lookup["snapshot_shelf"] == "A-12-02"
    check = c.post(f"/api/inventories/{inv2}/check", json={"barcode": "TAPE-0005", "found": True})
    assert check.json["record"]["result"] == "relabeled_since"
    assert check.json["record"]["replaced_by"] == "TAPE-9005"
