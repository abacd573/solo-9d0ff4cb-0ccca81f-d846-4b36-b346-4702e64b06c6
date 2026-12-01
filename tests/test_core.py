"""核心逻辑测试：追加段、退役终态、盘点快照、相邻段归并、失败回退、段回收。"""

import json
import os
import threading
import time

import pytest

from tape_library.core import MergeWriteError, RelabelWriteError, TapeError, TapeLibrary
from tape_library.seed import seed_demo_data


def seg(lib):
    return lib._segments()


def entries(lib, s):
    return lib._read_segment_entries(s)


def all_entries(lib):
    out = []
    for s in seg(lib):
        out.extend(entries(lib, s))
    return sorted(out, key=lambda e: e["seq"])


def test_lookup_and_history(seeded):
    tape = seeded.get_tape("TAPE-0002")
    assert tape["status"] == "placed"
    assert tape["shelf"] == "A-04-03"
    assert [h["shelf"] for h in tape["history"]] == ["A-02-01", "A-04-02", "A-04-03"]
    assert seeded.get_tape("NOPE") is None


def test_merge_keeps_current_location_and_drops_overwritten_history(seeded):
    before = seeded.get_tape("TAPE-0002")
    s = seg(seeded)
    seeded.merge_adjacent(s[0]["id"], s[1]["id"])
    after = seeded.get_tape("TAPE-0002")
    # 当前库位不变；段 1 中已被段 4 覆盖的旧库位 A-02-01 被删除
    assert after["shelf"] == before["shelf"] == "A-04-03"
    assert [h["seq"] for h in after["history"]] == [33, 36]
    # 未被覆盖的历史位置仍保留
    assert seeded.get_tape("TAPE-0007")["history"][0]["shelf"] == "C-05-01"




def test_append_only_and_retirement_terminal(seeded):
    before = all_entries(seeded)
    seeded.place("TAPE-0006", "E-02-01", "值班员")
    after = all_entries(seeded)
    assert len(after) == len(before) + 1
    # 旧文件内容原样保留，新条目追加在当前写入段末尾
    for old in before:
        assert old in after
    active = [s for s in seg(seeded) if s["status"] == "active"][-1]
    assert entries(seeded, active)[-1]["shelf"] == "E-02-01"

    assert seeded.get_tape("TAPE-0008")["status"] == "retired"
    assert seeded.get_tape("TAPE-0008")["shelf"] is None
    with pytest.raises(TapeError):
        seeded.place("TAPE-0008", "A-01-01")
    with pytest.raises(TapeError):
        seeded.retire("TAPE-0008")


def test_retire_requires_existing(seeded):
    with pytest.raises(TapeError):
        seeded.retire("UNKNOWN-TAPE")


def test_inventory_snapshot_does_not_copy(seeded):
    before_segments = {s["id"]: entries(seeded, s) for s in seg(seeded)}
    inv = seeded.start_inventory("值班员")
    # 开始盘点只封存写入段并记录段引用，不产生目录副本
    snap = json.loads((seeded.inventories_dir / inv["id"] / "snapshot.json").read_text())
    assert set(snap) == {"inventory_id", "created_at", "operator", "segment_ids", "max_seq", "expected_count", "note"}
    assert "entries" not in snap
    assert set(snap["segment_ids"]) == {s["id"] for s in seg(seeded) if s["status"] == "sealed"}
    # 原有段文件内容逐字节未变
    after_segments = {s["id"]: entries(seeded, s) for s in seg(seeded)}
    for seg_id, old_entries in before_segments.items():
        assert after_segments[seg_id] == old_entries
    assert seeded.get_inventory(inv["id"])["status"] == "open"


def test_inventory_lookup_uses_start_state(seeded):
    inv = seeded.start_inventory("值班员")
    lookup = seeded.snapshot_lookup(inv["id"], "TAPE-0003")
    assert lookup["snapshot_shelf"] == "C-02-03"
    # 盘点期间的移架不会改变开始目录
    seeded.place("TAPE-0003", "Z-99-01", "值班员")
    lookup = seeded.snapshot_lookup(inv["id"], "TAPE-0003")
    assert lookup["snapshot_shelf"] == "C-02-03"
    assert lookup["current"]["shelf"] == "Z-99-01"
    # 退役磁带在开始目录中即为退役
    lookup = seeded.snapshot_lookup(inv["id"], "TAPE-0013")
    assert lookup["retired_at_start"] is True
    assert lookup["snapshot_shelf"] is None


def test_inventory_found_reports_relocated_and_missing(seeded):
    inv = seeded.start_inventory("值班员")
    # 盘点期间把 TAPE-0003 从 C-02-03 移走
    seeded.place("TAPE-0003", "C-09-09", "值班员")
    rec = seeded.check_inventory(inv["id"], "TAPE-0003", True, "值班员")
    assert rec["result"] == "relocated"
    assert rec["expected_shelf"] == "C-02-03"
    assert rec["current_shelf"] == "C-09-09"

    rec = seeded.check_inventory(inv["id"], "TAPE-0001", True, "值班员")
    assert rec["result"] == "found"

    rec = seeded.check_inventory(inv["id"], "TAPE-0002", False, "值班员")
    assert rec["result"] == "missing"

    with pytest.raises(TapeError):
        seeded.check_inventory(inv["id"], "TAPE-9999", False, "值班员")


def test_inventory_continues_while_open_then_close_blocks(seeded):
    inv = seeded.start_inventory("值班员")
    progress = seeded.inventory_progress(inv["id"])
    assert progress["closed"] is False
    assert progress["stats"]["total"] > 0
    seeded.place("TAPE-0021X", "B-12-01", "值班员")
    # 目录外扫描仍可登记
    seeded.check_inventory(inv["id"], "TAPE-0021X", True, "值班员")
    seeded.close_inventory(inv["id"])
    with pytest.raises(TapeError):
        seeded.check_inventory(inv["id"], "TAPE-0001", True, "值班员")
    with pytest.raises(TapeError):
        seeded.snapshot_lookup(inv["id"], "TAPE-0001")


def test_merge_removes_overwritten_entries(seeded):
    s = seg(seeded)
    left, right = s[0]["id"], s[1]["id"]
    old_live = seeded._effective(seeded._live_entries_locked())
    eligible_before = len(entries(seeded, s[0])) + len(entries(seeded, s[1]))
    result = seeded.merge_adjacent(left, right)
    merged_seg = next(x for x in seg(seeded) if x["id"] == result["merged_id"])
    merged_entries = entries(seeded, merged_seg)
    assert len(merged_entries) == result["kept_count"]
    assert result["kept_count"] < eligible_before
    assert result["dropped_count"] == eligible_before - result["kept_count"]

    new_live = seeded._effective(seeded._live_entries_locked())
    old_view = {b: (v["status"], v["shelf"]) for b, v in old_live.items()}
    new_view = {b: (v["status"], v["shelf"]) for b, v in new_live.items()}
    assert new_view == old_view  # 解析结果完全等价
    # 旧段被回收（无盘点保护）
    assert result["reclaimed"] == [left, right]
    for old_id in (left, right):
        assert not (seeded.segments_dir / f"{old_id}.jsonl").exists()
    assert seeded.get_tape("TAPE-0003")["shelf"] == "C-02-03"


def test_merge_never_revives_retired_tape(seeded):
    # TAPE-0013 在段 1 中有库位，退役记录也在段 1，位于被归并的段内
    s = seg(seeded)
    retired_before = {
        b for b, v in seeded._effective(seeded._live_entries_locked()).items() if v["status"] == "retired"
    }
    seeded.merge_adjacent(s[0]["id"], s[1]["id"])
    after = seeded._effective(seeded._live_entries_locked())
    for barcode in retired_before:
        assert after[barcode]["status"] == "retired", barcode
        assert after[barcode]["shelf"] is None
    # TAPE-0013 的旧库位记录不应留在归并结果里
    merged = next(x for x in seg(seeded) if x["status"] == "sealed")
    text = " ".join(e.get("shelf") or "" for e in entries(seeded, merged))
    assert "B-07-02" not in text


def test_merge_requires_adjacent(seeded):
    s = seg(seeded)
    with pytest.raises(TapeError):
        seeded.merge_adjacent(s[0]["id"], s[2]["id"])


def test_merge_active_seals_it(seeded):
    s = seg(seeded)
    active = [x for x in s if x["status"] == "active"][0]
    prev = s[s.index(active) - 1]
    result = seeded.merge_adjacent(prev["id"], active["id"])
    # 归并写入段前会先封存它，并留下一个空的新写入段
    actives = [x for x in seg(seeded) if x["status"] == "active"]
    assert len(actives) == 1
    assert actives[0]["entry_count"] == 0
    assert result["merged_id"] not in {x["id"] for x in actives}


def test_merge_failure_keeps_original_segments_and_new_records(seeded):
    s = seg(seeded)
    snapshot_before = {x["id"]: entries(seeded, x) for x in s}
    seeded.place("TAPE-0006", "E-02-01", "值班员")
    snapshot_with_new = {x["id"]: entries(seeded, x) for x in s}
    with pytest.raises(MergeWriteError):
        seeded.merge_adjacent(s[0]["id"], s[1]["id"], simulate_failure=True)
    s_after = seg(seeded)
    assert [x["id"] for x in s_after] == [x["id"] for x in s]
    for seg_id, exp in snapshot_with_new.items():
        assert entries(seeded, s_after[[x["id"] for x in s_after].index(seg_id)]) == exp
    assert seeded.get_tape("TAPE-0006")["shelf"] == "E-02-01"
    # 没有留下半成品文件
    assert not list(seeded.segments_dir.glob("*.tmp"))


def test_merge_failure_during_active_merge_keeps_active(seeded):
    s = seg(seeded)
    active = s[-1]
    with pytest.raises(MergeWriteError):
        seeded.merge_adjacent(s[-2]["id"], active["id"], simulate_failure=True)
    # 封存动作已发生，但写入段和记录都还在
    active_now = [x for x in seg(seeded) if x["status"] == "active"]
    assert len(active_now) == 1
    assert seeded.get_tape("TAPE-0002")["shelf"] == "A-04-03"


def test_merge_keeps_snapshot_segments_until_inventory_closes(seeded):
    inv = seeded.start_inventory("值班员")
    s = seg(seeded)
    # 盘点开始后封存了写入段，再新建空写入段
    left, right = s[0]["id"], s[1]["id"]
    protected = seeded._protected_dir(inv["id"])
    # 开始盘点时用硬链接保护段文件：不复制内容（同 inode）
    for seg_id in (left, right):
        assert os.path.samefile(seeded.segments_dir / f"{seg_id}.jsonl", protected / f"{seg_id}.jsonl")
    result = seeded.merge_adjacent(left, right)
    # 旧段文件可回收；盘点通过 inventories/<id>/protected 下的硬链接仍能读开始目录
    assert set(result["reclaimed"]) == {left, right}
    for old_id in (left, right):
        assert not (seeded.segments_dir / f"{old_id}.jsonl").exists()
        assert (seeded._protected_dir(inv["id"]) / f"{old_id}.jsonl").exists()
    lookup = seeded.snapshot_lookup(inv["id"], "TAPE-0001")
    assert lookup["snapshot_shelf"] == "A-01-01"
    seeded.close_inventory(inv["id"])
    assert not (seeded._protected_dir(inv["id"])).exists()
    rebuilt = TapeLibrary(seeded.root)  # 模拟重启
    gced = rebuilt.collect_garbage()
    assert gced == []
    lookup_after = rebuilt.get_tape("TAPE-0001")
    assert lookup_after["shelf"] == "A-01-01"
    # 重新打开后目录解析仍一致
    assert rebuilt.get_tape("TAPE-0001")["shelf"] == "A-01-01"


def test_symlink_fallback_keeps_segments_until_close(seeded):
    """跨文件系统无法硬链接时退化为软链接，原段保留到盘点结束，快照仍可读。"""
    inv = seeded.start_inventory("值班员")
    s = seg(seeded)
    pdir = seeded._protected_dir(inv["id"])
    for seg_id in inv["snapshot"]["segment_ids"]:
        dst = pdir / f"{seg_id}.jsonl"
        dst.unlink()
        os.symlink(seeded.segments_dir / dst.name, dst)
    result = seeded.merge_adjacent(s[0]["id"], s[1]["id"])
    assert result["reclaimed"] == []
    assert seeded.snapshot_lookup(inv["id"], "TAPE-0001")["snapshot_shelf"] == "A-01-01"
    closed = seeded.close_inventory(inv["id"])
    assert set(closed["reclaimed"]) == {s[0]["id"], s[1]["id"]}
    for seg_id in (s[0]["id"], s[1]["id"]):
        assert not (seeded.segments_dir / f"{seg_id}.jsonl").exists()


def test_inventory_snapshot_survives_restart_and_gc(seeded):
    inv = seeded.start_inventory("值班员")
    s = seg(seeded)
    seeded.merge_adjacent(s[0]["id"], s[1]["id"])
    seeded.collect_garbage()
    reopened = TapeLibrary(seeded.root)
    lookup = reopened.snapshot_lookup(inv["id"], "TAPE-0002")
    assert lookup["snapshot_shelf"] == "A-04-03"
    progress = reopened.inventory_progress(inv["id"])
    assert len(progress["expected"]) == inv["expected_count"]


def test_inventory_expected_uses_fence_not_new_records(seeded):
    inv = seeded.start_inventory("值班员")
    seeded.place("TAPE-0022", "F-01-01", "值班员")  # 开始盘点后新增条码
    seeded.retire("TAPE-0003", "值班员", "")
    progress = seeded.inventory_progress(inv["id"])
    expected_barcodes = {r["barcode"] for r in progress["expected"]}
    assert "TAPE-0022" not in expected_barcodes
    # TAPE-0003 开始盘点时在架，仍应列入预期，扫描时记为盘点期间退役
    row = next(r for r in progress["expected"] if r["barcode"] == "TAPE-0003")
    rec = seeded.check_inventory(inv["id"], "TAPE-0003", True, "值班员")
    assert rec["result"] == "retired_since"


def test_restart_recovers_state(seeded):
    seeded.place("TAPE-0006", "E-02-01", "值班员")
    reopened = TapeLibrary(seeded.root)
    assert reopened.get_tape("TAPE-0006")["shelf"] == "E-02-01"
    # 重启后继续追加序号，不重复
    entry = reopened.place("TAPE-0005", "A-12-03", "值班员")
    assert entry["seq"] == seeded._state["last_seq"] + 1
    ids = [e["seq"] for e in all_entries(reopened)]
    assert len(ids) == len(set(ids))


def test_concurrent_place_during_merge_slow(seeded):
    s = seg(seeded)
    results = {}

    def do_merge():
        try:
            results["merge"] = seeded.merge_adjacent(s[0]["id"], s[1]["id"], delay_seconds=0.35)
        except Exception as exc:  # noqa: BLE001
            results["merge_error"] = exc

    t = threading.Thread(target=do_merge)
    t.start()
    time.sleep(0.1)
    # 归并写盘期间的值班登记应立即完成（锁只在提交时短暂持有）
    start = time.monotonic()
    seeded.place("TAPE-0006", "E-02-01", "值班员")
    elapsed = time.monotonic() - start
    t.join()
    assert elapsed < 0.3, elapsed
    assert "merge" in results
    assert seeded.get_tape("TAPE-0006")["shelf"] == "E-02-01"


def test_compaction_drops_old_retire_record(seeded):
    """同一磁带出现更晚的退役记录时，段内旧退役记录应被删除。"""
    s = seg(seeded)
    # 段 3 中 TAPE-0014 的库位 seq 31 早于退役 seq 32 → 保留；拼接后不会复活退役带。
    selected_old = seeded._read_segment_entries(s[2])
    all_live = seeded._live_entries_locked()
    kept = seeded.compact_entries(selected_old, all_live)
    kept_keys = {(e["barcode"], e["seq"]) for e in kept}
    for e in selected_old:
        if e["type"] != "retire":
            continue
        newer_retires = [
            x for x in all_live
            if x["barcode"] == e["barcode"] and x["type"] == "retire" and x["seq"] > e["seq"]
        ]
        if newer_retires:
            assert (e["barcode"], e["seq"]) not in kept_keys


def test_seal_empty_rejected_and_new_write_segment(seeded):
    seeded.seal_active()
    segs = seg(seeded)
    assert segs[-1]["status"] == "active"
    assert segs[-1]["entry_count"] == 0
    with pytest.raises(TapeError):
        seeded.seal_active()
    assert seeded.place("TAPE-0023", "G-01-01", "值班员")["seq"] > 0


def test_legacy_retire_before_location_in_history(seeded):
    # 即使历史里旧库位记录排在退役记录之前，解析仍为退役
    tape = seeded.get_tape("TAPE-0013")
    assert [h["type"] for h in tape["history"]] == ["location", "retire"]
    assert tape["status"] == "retired"


# ------------------------------------------------------------------ 换标
def test_relabel_switches_barcode_and_keeps_shelf(seeded):
    before = seeded.get_tape("TAPE-0002")
    assert before["status"] == "placed"
    shelf = before["shelf"]  # A-04-03
    entry = seeded.relabel("TAPE-0002", "TAPE-9002", "值班员", "标签破损")

    old = seeded.get_tape("TAPE-0002")
    assert old["status"] == "relabeled"
    assert old["shelf"] is None
    assert old["replaced_by"] == "TAPE-9002"
    assert old["seq"] == entry["seq"]
    assert old["event"]["shelf"] == shelf  # 提交时的库位记在换标记录上

    new = seeded.get_tape("TAPE-9002")
    assert new["status"] == "placed"
    assert new["shelf"] == shelf  # 新号沿用提交时库位
    assert new["seq"] == entry["seq"]
    # 新号历史包含把它接管进来的换标记录
    assert any(e["type"] == "relabel" and e["barcode"] == "TAPE-0002" for e in new["history"])
    assert new["replaced_from"] == ["TAPE-0002"]
    # 目录只追加了一行（演示数据共 38 条）
    assert len(all_entries(seeded)) == 38 + 1


def test_relabel_rejects_unknown_retired_or_already_relabeled(seeded):
    with pytest.raises(TapeError):
        seeded.relabel("NO-SUCH-TAPE", "TAPE-9001")
    with pytest.raises(TapeError):  # 退役是终态，不能换标
        seeded.relabel("TAPE-0013", "TAPE-9001")
    seeded.relabel("TAPE-0002", "TAPE-9002")
    with pytest.raises(TapeError):  # 旧号已停用，不能重复换标
        seeded.relabel("TAPE-0002", "TAPE-9003")
    with pytest.raises(TapeError):  # 新旧号相同
        seeded.relabel("TAPE-0001", "TAPE-0001")


def test_relabel_rejects_ever_registered_new_barcode(seeded):
    # 新号在任何位置 / 退役 / 换标里出现过都不行
    with pytest.raises(TapeError):
        seeded.relabel("TAPE-0001", "TAPE-0002")
    with pytest.raises(TapeError):
        seeded.relabel("TAPE-0001", "TAPE-0013")  # 已退役的号也算登记过
    seeded.relabel("TAPE-0002", "TAPE-9002")
    with pytest.raises(TapeError):  # TAPE-9002 已作为新号登记
        seeded.relabel("TAPE-0003", "TAPE-9002")


def test_relabeled_old_barcode_rejects_place_and_retire(seeded):
    seeded.relabel("TAPE-0002", "TAPE-9002")
    with pytest.raises(TapeError):
        seeded.place("TAPE-0002", "Z-01-01")
    with pytest.raises(TapeError):
        seeded.retire("TAPE-0002")
    # 新号可以正常移架
    seeded.place("TAPE-9002", "F-05-05")
    assert seeded.get_tape("TAPE-9002")["shelf"] == "F-05-05"
    # 旧号的换标去向不变，仍可查
    assert seeded.get_tape("TAPE-0002")["replaced_by"] == "TAPE-9002"


def test_relabel_chaining_keeps_original_destination_traceable(seeded):
    # 旧号 -> 新号 -> 新号移架 -> 再换标；最早的旧号去向仍指向第一个新号
    seeded.relabel("TAPE-0002", "TAPE-9002")
    seeded.place("TAPE-9002", "F-05-05")
    seeded.relabel("TAPE-9002", "TAPE-9902")
    oldest = seeded.get_tape("TAPE-0002")
    assert oldest["status"] == "relabeled"
    assert oldest["replaced_by"] == "TAPE-9002"  # 当时换成的号码，不被后续换标改写
    middle = seeded.get_tape("TAPE-9002")
    assert middle["status"] == "relabeled"
    assert middle["replaced_by"] == "TAPE-9902"
    newest = seeded.get_tape("TAPE-9902")
    assert newest["status"] == "placed"
    assert newest["shelf"] == "F-05-05"  # 第二次换标沿用当时库位


def test_relabel_append_only_single_entry(seeded):
    before = all_entries(seeded)
    active = [s for s in seg(seeded) if s["status"] == "active"][-1]
    active_before = entries(seeded, active)
    seeded.relabel("TAPE-0006", "TAPE-9006")
    after = all_entries(seeded)
    assert len(after) == len(before) + 1
    for old in before:
        assert old in after  # 旧记录一字未改
    added = [e for e in after if e not in before]
    assert len(added) == 1 and added[0]["type"] == "relabel"
    assert added[0]["barcode"] == "TAPE-0006"
    assert added[0]["new_barcode"] == "TAPE-9006"
    assert entries(seeded, active)[-1] == added[0]
    assert entries(seeded, active)[:-1] == active_before


def test_relabel_open_inventory_keeps_old_barcode_and_shelf(seeded):
    # 已经开始的盘点仍按当时的条码和库位查带
    inv = seeded.start_inventory("值班员")
    seeded.relabel("TAPE-0003", "TAPE-9003")
    lookup = seeded.snapshot_lookup(inv["id"], "TAPE-0003")
    assert lookup["snapshot_shelf"] == "C-02-03"  # 开始时的旧号、旧库位
    assert lookup["retired_at_start"] is False
    # 新号不在开始目录里
    assert seeded.snapshot_lookup(inv["id"], "TAPE-9003")["snapshot_shelf"] is None
    # 旧号在进行中的盘点里仍可登记扫描：盘点期间换标记为 relabeled_since，并记录去向
    rec = seeded.check_inventory(inv["id"], "TAPE-0003", True, "值班员")
    assert rec["result"] == "relabeled_since"
    assert rec["expected_shelf"] == "C-02-03"
    assert rec["replaced_by"] == "TAPE-9003"
    # 新号不在开始目录，扫描到记为目录外
    rec_new = seeded.check_inventory(inv["id"], "TAPE-9003", True, "值班员")
    assert rec_new["result"] == "unexpected"
    progress = seeded.inventory_progress(inv["id"])
    expected_barcodes = {r["barcode"] for r in progress["expected"]}
    assert "TAPE-0003" in expected_barcodes
    assert "TAPE-9003" not in expected_barcodes
    assert progress["stats"]["relabeled_since"] == 1


def test_relabel_new_inventory_counts_only_new_barcode(seeded):
    seeded.relabel("TAPE-0003", "TAPE-9003")
    inv = seeded.start_inventory("值班员")  # 换标后新开的盘点
    progress = seeded.inventory_progress(inv["id"])
    expected_barcodes = {r["barcode"] for r in progress["expected"]}
    assert "TAPE-9003" in expected_barcodes
    assert "TAPE-0003" not in expected_barcodes  # 停用旧号不计为在架
    row = next(r for r in progress["expected"] if r["barcode"] == "TAPE-9003")
    assert row["shelf"] == "C-02-03"  # 接管时的库位


def test_relabel_survives_restart(seeded):
    seeded.relabel("TAPE-0002", "TAPE-9002", "值班员", "标签破损")
    reopened = TapeLibrary(seeded.root)
    old = reopened.get_tape("TAPE-0002")
    assert old["status"] == "relabeled"
    assert old["replaced_by"] == "TAPE-9002"
    new = reopened.get_tape("TAPE-9002")
    assert new["status"] == "placed"
    assert new["shelf"] == "A-04-03"
    # 重启后新号仍可继续登记，序号不重复
    entry = reopened.place("TAPE-9002", "G-09-09")
    assert entry["seq"] == reopened._state["last_seq"]


def test_relabel_simulated_failure_changes_nothing(seeded):
    s = seg(seeded)
    snapshot = {x["id"]: entries(seeded, x) for x in s}
    last_seq = seeded._state["last_seq"]
    with pytest.raises(RelabelWriteError):
        seeded.relabel("TAPE-0002", "TAPE-9002", simulate_failure=True)
    # 段文件内容与清单完全不变
    for seg_dict in seg(seeded):
        assert entries(seeded, seg_dict) == snapshot[seg_dict["id"]]
    assert seeded._state["last_seq"] == last_seq
    assert seeded.get_tape("TAPE-0002")["status"] == "placed"
    assert seeded.get_tape("TAPE-9002") is None
    assert not list(seeded.segments_dir.glob("*.tmp"))


def test_relabel_record_survives_merge_and_old_direction_still_queryable(seeded):
    seeded.relabel("TAPE-0002", "TAPE-9002")
    seeded.place("TAPE-9002", "F-05-05")  # 新号后来移架
    s = seg(seeded)
    # 归并包含换标记录的相邻段，逐步把全部段归并成一段
    seeded.merge_adjacent(s[0]["id"], s[1]["id"])
    s2 = seg(seeded)
    seeded.merge_adjacent(s2[0]["id"], s2[1]["id"])
    s3 = seg(seeded)
    seeded.merge_adjacent(s3[0]["id"], s3[1]["id"])
    # 全部归并成一段后，换标记录仍在
    live = all_entries(seeded)
    relabels = [e for e in live if e["type"] == "relabel"]
    assert len(relabels) == 1
    assert relabels[0]["barcode"] == "TAPE-0002"
    assert relabels[0]["new_barcode"] == "TAPE-9002"
    # 旧号去向仍可查；新号在架且保留移架后的库位
    assert seeded.get_tape("TAPE-0002")["replaced_by"] == "TAPE-9002"
    assert seeded.get_tape("TAPE-9002")["shelf"] == "F-05-05"


def test_relabel_then_restart_with_merge_survives(seeded):
    seeded.relabel("TAPE-0005", "TAPE-9005")
    s = seg(seeded)
    seeded.merge_adjacent(s[0]["id"], s[1]["id"])
    reopened = TapeLibrary(seeded.root)  # 模拟重启
    old = reopened.get_tape("TAPE-0005")
    assert old["status"] == "relabeled"
    assert old["replaced_by"] == "TAPE-9005"
    assert reopened.get_tape("TAPE-9005")["status"] == "placed"


def test_relabel_preserves_effective_view_under_merge(seeded):
    seeded.relabel("TAPE-0002", "TAPE-9002")
    before = {
        b: (v["status"], v["shelf"])
        for b, v in seeded._effective(seeded._live_entries_locked()).items()
    }
    s = seg(seeded)
    seeded.merge_adjacent(s[0]["id"], s[1]["id"])
    s2 = seg(seeded)
    seeded.merge_adjacent(s2[0]["id"], s2[1]["id"])
    s3 = seg(seeded)
    seeded.merge_adjacent(s3[0]["id"], s3[1]["id"])
    after = {
        b: (v["status"], v["shelf"])
        for b, v in seeded._effective(seeded._live_entries_locked()).items()
    }
    assert after == before


def test_relabel_segment_write_oserror_rolls_back(seeded, monkeypatch):
    """段文件写入真实抛 OSError：网页报错，原目录一字节不变。"""
    import builtins
    import tape_library.core as core_module

    real_open = builtins.open
    seg_dir = seeded.segments_dir

    def failing_open(path, *args, **kwargs):
        mode = args[0] if args else kwargs.get("mode", "")
        fh = real_open(path, *args, **kwargs)
        if str(path).startswith(str(seg_dir)) and "a" in mode:
            def boom(*_a, **_k):
                raise OSError("模拟磁盘满")
            fh.write = boom
        return fh

    before = all_entries(seeded)
    before_seq = seeded._state["last_seq"]
    monkeypatch.setattr(core_module, "open", failing_open, raising=False)
    with pytest.raises(RelabelWriteError):
        seeded.relabel("TAPE-0002", "TAPE-9002")
    monkeypatch.undo()
    assert all_entries(seeded) == before
    assert seeded._state["last_seq"] == before_seq
    assert seeded.get_tape("TAPE-0002")["status"] == "placed"
    assert seeded.get_tape("TAPE-9002") is None
    assert not list(seg_dir.glob("*.tmp"))
    # 故障排除后同一换标可成功
    seeded.relabel("TAPE-0002", "TAPE-9002")
    assert seeded.get_tape("TAPE-9002")["status"] == "placed"


def test_relabel_state_commit_failure_recovers_as_complete_result(seeded, monkeypatch):
    """段行已落盘但 state.json 提交失败：内存回滚，重启后恢复为完整换标结果（无中间态）。"""
    def failing_save_state(_state=None):
        raise OSError("模拟 state.json 写失败")

    last_seq_before = seeded._state["last_seq"]
    monkeypatch.setattr(seeded, "_save_state", failing_save_state)
    with pytest.raises(RelabelWriteError):
        seeded.relabel("TAPE-0004", "TAPE-9004")
    monkeypatch.undo()
    # 同进程内存已回滚
    assert seeded._state["last_seq"] == last_seq_before
    # 重启按段行重算 → 完整换标结果，而不是半条状态
    reopened = TapeLibrary(seeded.root)
    old = reopened.get_tape("TAPE-0004")
    new = reopened.get_tape("TAPE-9004")
    assert old["status"] == "relabeled" and old["replaced_by"] == "TAPE-9004"
    assert new["status"] == "placed" and new["shelf"] == "A-04-01"
    seqs = [e["seq"] for e in reopened._live_entries_locked()]
    assert len(seqs) == len(set(seqs))  # 序号连续无重复


def test_relabel_then_kill_process_leaves_no_half_state(seeded):
    """换标完成后进程被 kill -9：重启后仍是完整换标结果。"""
    import subprocess
    import sys as _sys

    seeded.relabel("TAPE-0007", "TAPE-9007")
    project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    code = (
        "import sys; sys.path.insert(0, %r);"
        "from tape_library.core import TapeLibrary;"
        "TapeLibrary(%r);"
        "import time; time.sleep(20)"
    ) % (project_root, str(seeded.root))
    proc = subprocess.Popen([_sys.executable, "-I", "-c", code],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    import time
    time.sleep(0.8)
    proc.kill()
    proc.wait()
    reopened = TapeLibrary(seeded.root)
    assert reopened.get_tape("TAPE-0007")["status"] == "relabeled"
    assert reopened.get_tape("TAPE-9007")["replaced_from"] == ["TAPE-0007"]
    assert not list((seeded.root / "segments").glob("*.tmp"))
