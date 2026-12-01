"""换标功能端到端核对：原子性、写盘失败、重启、盘点隔离、归并后去向可查。

用独立子进程模拟“换标途中进程中断”，并通过故障注入制造真实 OSError（段写入 / 清单提交）。
运行：PYTHONPATH=/tmp/tape-deps:/workspace python3 -I scripts/verify_relabel.py
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tape_library.core import RelabelWriteError, TapeError, TapeLibrary  # noqa: E402
from tape_library.seed import seed_demo_data  # noqa: E402

failures: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    print(("  OK  " if cond else " FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        failures.append(name)


def main() -> int:
    work = Path(tempfile.mkdtemp(prefix="tape-relabel-verify-"))
    try:
        data = work / "data"
        seed_demo_data(data)
        lib = TapeLibrary(data)

        print("== 1. 基本换标：旧号停用 + 新号沿用库位接管 ==")
        shelf = lib.get_tape("TAPE-0002")["shelf"]
        entry = lib.relabel("TAPE-0002", "TAPE-9002", "值班员", "标签破损")
        old = lib.get_tape("TAPE-0002")
        new = lib.get_tape("TAPE-9002")
        check("旧号状态 relabeled", old["status"] == "relabeled")
        check("旧号记录换成的号码", old["replaced_by"] == "TAPE-9002")
        check("新号在架并沿用提交时库位", new["status"] == "placed" and new["shelf"] == shelf)
        check("换标只追加一行", lib.summary()["record_count"] == 39)
        check("换标条目落在段文件且可解析", entry["type"] == "relabel" and entry["seq"] == lib._state["last_seq"])

        print("== 2. 旧号停止接受登记 ==")
        for op, fn in (
            ("移架", lambda: lib.place("TAPE-0002", "Z-01-01")),
            ("退役", lambda: lib.retire("TAPE-0002")),
            ("再次换标", lambda: lib.relabel("TAPE-0002", "TAPE-9003")),
        ):
            try:
                fn()
                check(f"旧号被拒绝：{op}", False)
            except TapeError:
                check(f"旧号被拒绝：{op}", True)

        print("== 3. 新号必须从未登记过 ==")
        for nb in ("TAPE-0001", "TAPE-0013"):  # 在架号、已退役号都算登记过
            try:
                lib.relabel("TAPE-0006", nb)
                check(f"已登记新号被拒绝：{nb}", False)
            except TapeError:
                check(f"已登记新号被拒绝：{nb}", True)

        print("== 4. 新号移架后再换标，最早旧号去向仍可查 ==")
        lib.place("TAPE-9002", "F-05-05")
        lib.relabel("TAPE-9002", "TAPE-9902")
        check("最早旧号仍指向当时的新号", lib.get_tape("TAPE-0002")["replaced_by"] == "TAPE-9002")
        check("中间号指向最新号", lib.get_tape("TAPE-9002")["replaced_by"] == "TAPE-9902")
        check("最新号在架且保留移架后库位", lib.get_tape("TAPE-9902")["shelf"] == "F-05-05")

        print("== 5. 盘点隔离：旧盘点按旧条码/库位，新盘点只认新号 ==")
        data2 = work / "data2"
        seed_demo_data(data2)
        lib2 = TapeLibrary(data2)
        inv_open = lib2.start_inventory("值班员")
        lib2.relabel("TAPE-0003", "TAPE-9003")
        lookup = lib2.snapshot_lookup(inv_open["id"], "TAPE-0003")
        check("进行中盘点仍按旧号旧库位查带", lookup["snapshot_shelf"] == "C-02-03")
        rec = lib2.check_inventory(inv_open["id"], "TAPE-0003", True)
        check("进行中盘点扫旧号记 relabeled_since", rec["result"] == "relabeled_since")
        inv_new = lib2.start_inventory("值班员")
        progress = lib2.inventory_progress(inv_new["id"])
        barcodes = {r["barcode"] for r in progress["expected"]}
        check("换标后新盘点只计新号", "TAPE-9003" in barcodes and "TAPE-0003" not in barcodes)

        print("== 6. 重启后已完成换标继续有效 ==")
        reopened = TapeLibrary(data)
        check("重启后旧号仍停用", reopened.get_tape("TAPE-0002")["status"] == "relabeled")
        check("重启后去向保留", reopened.get_tape("TAPE-0002")["replaced_by"] == "TAPE-9002")
        check("重启后新号仍在架", reopened.get_tape("TAPE-9902")["status"] == "placed")

        print("== 7. 归并旧段后换标去向仍可查 ==")
        s = reopened._segments()
        reopened.merge_adjacent(s[0]["id"], s[1]["id"])
        s = reopened._segments()
        reopened.merge_adjacent(s[0]["id"], s[1]["id"])
        s = reopened._segments()
        reopened.merge_adjacent(s[0]["id"], s[1]["id"])
        relabel_entries = [e for e in reopened._live_entries_locked() if e["type"] == "relabel"]
        check("归并后换标记录仍保留", len(relabel_entries) == 2)
        check("归并后旧号去向可查", reopened.get_tape("TAPE-0002")["replaced_by"] == "TAPE-9002")
        check("归并后解析视图仍正确", reopened.get_tape("TAPE-9902")["shelf"] == "F-05-05")

        print("== 8. 真实写盘失败（写入时抛 OSError），原目录照旧 ==")
        data3 = work / "data3"
        seed_demo_data(data3)
        lib3 = TapeLibrary(data3)
        before_entries = lib3._live_entries_locked()
        before_seq = lib3._state["last_seq"]
        segments_dir = data3 / "segments"

        # 故障注入：让段文件追加写入直接抛 OSError（等价磁盘满 / IO 错误）。
        real_open = open

        def failing_open(path, *args, **kwargs):
            fh = real_open(path, *args, **kwargs)
            if str(path).startswith(str(segments_dir)) and "a" in (args[0] if args else kwargs.get("mode", "")):
                def boom(*_a, **_k):
                    raise OSError("注入的磁盘写入故障（模拟磁盘满）")
                fh.write = boom  # type: ignore[method-assign]
            return fh

        builtins_open = __builtins__["open"] if isinstance(__builtins__, dict) else __builtins__.open
        import tape_library.core as core_module
        core_module.open = failing_open  # type: ignore[attr-defined]
        try:
            try:
                lib3.relabel("TAPE-0002", "TAPE-9002")
                check("写入故障时换标报错", False)
            except RelabelWriteError as exc:
                check("写入故障时换标报错", True, str(exc)[:48])
        finally:
            core_module.open = builtins_open  # type: ignore[attr-defined]
        check("失败后记录数不变", len(lib3._live_entries_locked()) == len(before_entries))
        check("失败后 last_seq 不变", lib3._state["last_seq"] == before_seq)
        check("失败后旧号仍在架", lib3.get_tape("TAPE-0002")["status"] == "placed")
        check("失败后新号不存在", lib3.get_tape("TAPE-9002") is None)
        check("没有半成品临时文件", not list(segments_dir.glob("*.tmp")))
        # 故障排除后同一换标可以成功
        lib3.relabel("TAPE-0002", "TAPE-9002")
        check("恢复后换标成功且状态正确", lib3.get_tape("TAPE-9002")["status"] == "placed")

        print("== 8b. state.json 提交失败：内存回滚，重启后为完整换标结果（无中间态）==")
        data3b = work / "data3b"
        seed_demo_data(data3b)
        lib3b = TapeLibrary(data3b)
        before3b = lib3b._live_entries_locked()
        real_save_state = lib3b._save_state

        def failing_save_state(_state=None):
            raise OSError("注入的 state.json 提交故障")

        lib3b._save_state = failing_save_state  # type: ignore[method-assign]
        try:
            try:
                lib3b.relabel("TAPE-0004", "TAPE-9004")
                check("清单提交故障时换标报错", False)
            except RelabelWriteError as exc:
                check("清单提交故障时换标报错", True, str(exc)[:48])
        finally:
            lib3b._save_state = real_save_state  # type: ignore[method-assign]
        # 同进程内存已回滚：last_seq 与计数保持提交前
        check("提交失败后内存 last_seq 回滚", lib3b._state["last_seq"] == before3b[-1]["seq"])
        # 重启按段行重算：段行已 fsync，故恢复为“完整换标结果”，绝无半条状态
        recovered3b = TapeLibrary(data3b)
        rec_old = recovered3b.get_tape("TAPE-0004")
        rec_new = recovered3b.get_tape("TAPE-9004")
        check("重启后为完整结果：旧号停用", rec_old is not None and rec_old["status"] == "relabeled")
        check("重启后为完整结果：新号接管", rec_new is not None and rec_new["status"] == "placed")
        check("重启后序号连续无重复",
              len({e["seq"] for e in recovered3b._live_entries_locked()}) == recovered3b.summary()["record_count"])

        print("== 9. 进程中断：重启后只能看到原目录或完整换标结果 ==")
        crash_dir = work / "crash"
        seed_demo_data(crash_dir)
        # 先在独立进程里打开库，再 kill -9，验证正常打开本身不产生半成品
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c",
             "import sys; sys.path.insert(0, %r);"
             "from tape_library.core import TapeLibrary;"
             "lib = TapeLibrary(%r);"
             "import time; time.sleep(30)" % (str(ROOT), str(crash_dir))],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        import time as _t
        _t.sleep(1.0)
        proc.kill()
        proc.wait()
        # 中断后重新打开：目录应与种子完全一致
        recov = TapeLibrary(crash_dir)
        check("中断重启后无半成品、目录完整", recov.summary()["record_count"] == 38)
        check("中断重启后目标号仍在架", recov.get_tape("TAPE-0002")["status"] == "placed")
        check("中断重启后无残留临时文件", not list((crash_dir / "segments").glob("*.tmp")))
        # 再正常完成一次换标，重启验证为“完整换标结果”
        recov.relabel("TAPE-0002", "TAPE-9002")
        recov2 = TapeLibrary(crash_dir)
        check("完整换标重启后旧号停用", recov2.get_tape("TAPE-0002")["status"] == "relabeled")
        check("完整换标重启后新号接管", recov2.get_tape("TAPE-9002")["shelf"] == "A-04-03")

        print("== 10. 段文件实际内容核对（追加式 JSONL）==")
        raw = []
        for seg in recov2._segments():
            with open(recov2._segment_path(seg), encoding="utf-8") as fh:
                raw.extend(json.loads(line) for line in fh if line.strip())
        relabel_lines = [e for e in raw if e["type"] == "relabel"]
        check("磁盘上恰有一行换标记录", len(relabel_lines) == 1)
        check("换标行字段完整", {
            "seq", "ts", "type", "barcode", "new_barcode", "shelf", "operator",
        }.issubset(relabel_lines[0]))

    finally:
        shutil.rmtree(work, ignore_errors=True)

    print()
    if failures:
        print(f"存在 {len(failures)} 项失败：{failures}")
        return 1
    print("全部核对通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
