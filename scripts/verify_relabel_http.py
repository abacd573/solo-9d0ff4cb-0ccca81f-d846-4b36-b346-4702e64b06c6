"""对真实运行的 Flask 服务做换标 HTTP 全流程核对（等价容器内验证）。

启动 run.py 子进程，用 urllib 走真实网络栈：页面渲染、换标 API、
409 写盘失败、盘点交互、进程重启持久化。
运行：PYTHONPATH=/tmp/tape-deps python3 -I scripts/verify_relabel_http.py
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PORT = "5077"
BASE = f"http://127.0.0.1:{PORT}"
failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("  OK  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        failures.append(name)


def request(method: str, path: str, payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        headers={"Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def get_page(path: str) -> tuple[int, str]:
    with urllib.request.urlopen(BASE + path, timeout=8) as resp:
        return resp.status, resp.read().decode()


def wait_healthy(proc, deadline_s: float = 20) -> bool:
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(BASE + "/api/health", timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def start(data_dir: str) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.environ.get("SMOKE_PYTHONPATH", "/tmp/tape-deps")
    env["TAPE_DATA_DIR"] = data_dir
    env["PORT"] = PORT
    env["TAPE_DEMO_MODE"] = "1"
    env["TAPE_SEED_DEMO"] = "1"
    # 不用 -I：需要 PYTHONPATH 找到 flask；env 已显式限定，不依赖当前目录。
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "run.py")],
        cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    if not wait_healthy(proc):
        out = proc.stdout.read().decode() if proc.stdout else ""
        raise RuntimeError("server not healthy:\n" + out)
    return proc


def main() -> int:
    work = tempfile.mkdtemp(prefix="tape-relabel-http-")
    data = os.path.join(work, "data")
    proc = start(data)
    try:
        print("== 1. 查带页含换标入口 ==")
        status, html = get_page("/tapes/TAPE-0002")
        check("查带页 200", status == 200)
        check("含换标表单", 'id="relabel-form"' in html)
        check("含提交换标按钮", "提交换标" in html)
        check("含演示写盘失败按钮", "演示写盘失败" in html)
        check("含当前库位提示", "A-04-03" in html)

        print("== 2. 提交换标 ==")
        code, body = request("POST", "/api/tapes/relabel", {
            "old_barcode": "TAPE-0002", "new_barcode": "TAPE-9002",
            "operator": "值班员", "note": "标签破损",
        })
        check("换标 200", code == 200, str(body.get("error", "")))
        check("返回换标条目", body["entry"]["type"] == "relabel")
        check("沿用提交时库位", body["entry"]["shelf"] == "A-04-03")
        check("返回跳转地址", body["redirect"].endswith("/tapes/TAPE-9002"))

        print("== 3. 旧号停用、新号接管 ==")
        code, body = request("GET", "/api/tapes/TAPE-0002")
        check("旧号 relabeled", code == 200 and body["tape"]["status"] == "relabeled")
        check("旧号记录去向", body["tape"]["replaced_by"] == "TAPE-9002")
        code, body = request("GET", "/api/tapes/TAPE-9002")
        check("新号在架", code == 200 and body["tape"]["status"] == "placed")
        check("新号库位", body["tape"]["shelf"] == "A-04-03")
        check("新号历史含换标", any(h["type"] == "relabel" for h in body["tape"]["history"]))

        print("== 4. 旧号页显示换标去向，且无写操作表单 ==")
        status, html = get_page("/tapes/TAPE-0002")
        check("旧号页 200", status == 200)
        check("显示已换标停用", "已换标停用" in html)
        check("显示新号链接", "/tapes/TAPE-9002" in html)
        check("旧号页无移架表单", 'id="place-form"' not in html)
        check("旧号页无换标表单", 'id="relabel-form"' not in html)

        print("== 5. 校验错误返回 400 ==")
        code, _ = request("POST", "/api/tapes/relabel",
                          {"old_barcode": "NOPE", "new_barcode": "TAPE-9001"})
        check("旧号不存在 400", code == 400)
        code, _ = request("POST", "/api/tapes/relabel",
                          {"old_barcode": "TAPE-0001", "new_barcode": "TAPE-0003"})
        check("新号已登记 400", code == 400)
        code, _ = request("POST", "/api/tapes/place",
                          {"barcode": "TAPE-0002", "shelf": "Z-01-01"})
        check("旧号移架被拒 400", code == 400)

        print("== 6. 演示写盘失败返回 409，原目录照旧 ==")
        rec_before = request("GET", "/api/summary")[1]["summary"]["record_count"]
        code, body = request("POST", "/api/tapes/relabel", {
            "old_barcode": "TAPE-0006", "new_barcode": "TAPE-9006", "simulate_failure": True,
        })
        check("写盘失败 409", code == 409)
        check("标记 relabel_failed", body.get("relabel_failed") is True)
        rec_after = request("GET", "/api/summary")[1]["summary"]["record_count"]
        check("失败后记录数不变", rec_after == rec_before)
        check("旧号仍在架", request("GET", "/api/tapes/TAPE-0006")[1]["tape"]["status"] == "placed")
        code, _ = request("GET", "/api/tapes/TAPE-9006")
        check("新号未创建 404", code == 404)

        print("== 7. 盘点交互 ==")
        # 换标后新开盘点只认新号
        code, body = request("POST", "/api/inventories", {"operator": "值班员"})
        inv_id = body["inventory"]["id"]
        progress = request("GET", f"/api/inventories/{inv_id}")[1]
        barcodes = {r["barcode"] for r in progress["expected"]}
        check("新盘点含新号", "TAPE-9002" in barcodes)
        check("新盘点不含旧号", "TAPE-0002" not in barcodes)
        request("POST", f"/api/inventories/{inv_id}/close")

        # 已开始盘点期间换标：旧号按快照查带，扫描记 relabeled_since
        inv2 = request("POST", "/api/inventories", {"operator": "值班员"})[1]["inventory"]["id"]
        request("POST", "/api/tapes/relabel",
                {"old_barcode": "TAPE-0005", "new_barcode": "TAPE-9005"})
        lookup = request("GET", f"/api/inventories/{inv2}/lookup/TAPE-0005")[1]
        check("旧盘点仍按旧库位", lookup["snapshot_shelf"] == "A-12-02")
        check("查带显示当前已停用", lookup["current"]["status"] == "relabeled")
        check("查带显示去向", lookup["current"]["replaced_by"] == "TAPE-9005")
        check_rec = request("POST", f"/api/inventories/{inv2}/check",
                            {"barcode": "TAPE-0005", "found": True})[1]["record"]
        check("扫描记 relabeled_since", check_rec["result"] == "relabeled_since")
        check("扫描记录去向", check_rec["replaced_by"] == "TAPE-9005")
        inv_page = get_page(f"/inventories/{inv2}")[1]
        check("盘点页含换标统计", "盘点期间换标" in inv_page)

        print("== 8. 重启后换标继续有效 ==")
        proc.terminate()
        proc.wait(timeout=8)
        proc = start(data)
        old = request("GET", "/api/tapes/TAPE-0002")[1]["tape"]
        new = request("GET", "/api/tapes/TAPE-9002")[1]["tape"]
        check("重启后旧号仍停用", old["status"] == "relabeled" and old["replaced_by"] == "TAPE-9002")
        check("重启后新号仍在架", new["status"] == "placed" and new["shelf"] == "A-04-03")
        # 重启后新号还能继续移架
        code, _ = request("POST", "/api/tapes/place",
                          {"barcode": "TAPE-9002", "shelf": "H-08-08"})
        check("重启后新号可移架", code == 200)
        check("移架生效", request("GET", "/api/tapes/TAPE-9002")[1]["tape"]["shelf"] == "H-08-08")
        check("旧号去向不变", request("GET", "/api/tapes/TAPE-0002")[1]["tape"]["replaced_by"] == "TAPE-9002")

    finally:
        proc.terminate()
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(work, ignore_errors=True)

    print()
    if failures:
        print(f"存在 {len(failures)} 项失败：{failures}")
        return 1
    print("HTTP 全流程核对通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
