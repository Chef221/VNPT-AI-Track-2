#!/usr/bin/env python3
"""Màn hình tiến độ của một batch. Chỉ đọc tệp trong thư mục job, không gọi model, không ghi gì.

    python3 bench/tien_do.py <thư mục job> [tổng số đề=100] [giây làm mới=10; 0 thì in một lần rồi thoát]

Đề public không có bộ chấm nên màn hình không nói đúng hay sai, chỉ nói đã xong chưa và dừng vì sao.
"""
import json
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

DUNG = {"finish": "tự kết thúc", "time_budget": "hết giờ", "max_steps": "hết số lượt"}
da_doc = {}  # lượt đã xong không đổi nữa, chỉ đọc một lần


def doc(p):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def luc(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def mot_luot(d):
    if d in da_doc:
        return da_doc[d]
    r = doc(d / "result.json")
    if not r or not r.get("finished_at"):
        return None
    t = doc(d / "agent" / "trajectory.json") or {}
    a, loi = r.get("agent_execution") or {}, (r.get("exception_info") or {}).get("exception_type")
    ly_do = (t.get("extra") or {}).get("stopped_reason") or "không có nhật ký"
    da_doc[d] = x = dict(
        ten=d.name.split("__")[0], xong=luc(r["finished_at"]),
        giay=luc(a["finished_at"]) - luc(a["started_at"]) if a.get("started_at") and a.get("finished_at") else 0,
        goi=sum(s.get("source") == "agent" for s in t.get("steps") or []),
        token=((t.get("final_metrics") or {}).get("extra") or {}).get("total_tokens") or 0,
        dung=f"lỗi {loi}" if loi else DUNG.get(ly_do, ly_do))
    return x


def gio(s):
    return f"{int(s // 3600)} giờ {int(s % 3600 // 60):02d} phút" if s >= 3600 else f"{int(s // 60)} phút"


def ve(job, tong):
    cac = [d for d in job.iterdir() if d.is_dir() and "__" in d.name] if job.is_dir() else []
    xong = sorted((x for d in cac if (x := mot_luot(d))), key=lambda x: x["xong"])
    chay = [d.name.split("__")[0] for d in cac if d not in da_doc]
    n = len(xong)
    print(f"Batch {job.name}   {datetime.now():%H:%M:%S}\n")
    print(f"  [{'#' * (40 * n // tong):<40}]  {n}/{tong} đề đã xong\n")
    if cac:
        bat_dau = min(d.stat().st_ctime for d in cac) if not xong else min(x["xong"] - x["giay"] for x in xong)
        qua = (xong[-1]["xong"] if n >= tong else time.time()) - bat_dau
        con = f", còn khoảng {gio(qua / n * (tong - n))}" if 5 <= n < tong else ""
        print(f"  Đã chạy {gio(qua)}{con}")
    if n:
        print("  Dừng vì: " + ", ".join(f"{k} {v}" for k, v in Counter(x["dung"] for x in xong).most_common()))
        print(f"  Token: {sum(x['token'] for x in xong):,} (trung bình {sum(x['token'] for x in xong) // n:,} mỗi đề)")
    print("\n  Đang chạy: " + (", ".join(sorted(chay)) or "không có"))
    print(f"\n  {'Xong lúc':<10}{'Đề':<42}{'Giây':>5}{'Gọi':>5}{'Token':>11}  Dừng vì")
    for x in reversed(xong[-20:]):
        print(f"  {datetime.fromtimestamp(x['xong']):%H:%M:%S}  {x['ten']:<42}{x['giay']:>5.0f}{x['goi']:>5}{x['token']:>11,}  {x['dung']}")
    return n >= tong


def main():
    job, tong = Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 100
    nghi = int(sys.argv[3]) if len(sys.argv) > 3 else 10
    while True:
        if nghi:
            print("\033[2J\033[H", end="")
        if ve(job, tong) or not nghi:
            return
        print(f"\n  Tự làm mới sau {nghi} giây. Ctrl-C chỉ tắt màn hình này, batch vẫn chạy.", flush=True)
        time.sleep(nghi)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
