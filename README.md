# VNPT-AI-Track-2

Harness cho **VNPT AI Hackathon, Track 2: The Builder**. Một agent chạy trên Harbor, tự làm các đề việc văn phòng: xử lý tệp, thao tác trên trang web nội bộ và điều khiển phần mềm qua màn hình.

Batch `kn0003` (26/12/2026) chạy bằng đúng mã trong `src/` và đạt **93,7 điểm** trên bộ public 100 đề. Bản trước, `kn0002`, đạt 81,8 điểm.

## Cách hoạt động

1. **Mở đầu:** đọc sẵn tài liệu, ảnh và trang web đầu tiên của đề.
2. **Thu dữ liệu:** v-flash tải trọn danh sách, trang chi tiết và tệp đính kèm. Đề đã đủ dữ liệu thì bỏ qua bước này.
3. **Quyết:** v-pro ghi rõ từng quy tắc, viết chương trình, chạy trong vùng tạm rồi chốt.
4. **Chốt và gửi:** harness chép tệp kết quả, gửi từng việc lên ứng dụng một lần, đọc câu trả lời và chỉ làm lại phần thiếu.

Đề màn hình do v-pro lái trực tiếp: nhìn ảnh, gửi chuỗi thao tác, kiểm lại trước nút quan trọng.

Mỗi đề có 600 giây, harness dừng ở 560 giây.

## Mã nguồn

| Tệp trong `src/t2_harness` | Việc |
|---|---|
| `agent.py` | Vòng lặp chính, đồng hồ của đề |
| `desk.py` | Đọc sẵn tài liệu, điều phối bước thu và bước quyết |
| `decide.py` | Phiên quyết, chốt kết quả, gửi việc |
| `gather.py` | Gom và mô tả dữ liệu cho phiên quyết |
| `docs.py` | Đọc PDF và ảnh |
| `web.py` | Tải trang, dò API, soạn và gửi biểu mẫu |
| `screen.py` | Điều khiển màn hình |
| `gateway.py` | Gọi model, điều nhịp khi gặp 429 |
| `history.py` | Rút gọn lịch sử hội thoại |
| `guard.py` | Chặn lệnh gửi, ghi hay sửa sai chỗ |
| `box.py`, `tools.py`, `trace.py` | Chạy lệnh trong container, khai báo công cụ, ghi nhật ký |

## Chạy

Cần bộ kit của ban tổ chức và tệp `.env.team` trong thư mục kit. Kho này không chứa kit, đề hay key.

```bash
cd <thư mục kit>
PYTHONPATH=<thư mục kho>/src .venv/bin/track2 run -p tasks/examples/<tên đề> --agent-import-path t2_harness.agent:T2Agent
```

Chạy đủ 100 đề, 2 đề song song:

```bash
PYTHONPATH=<thư mục kho>/src .venv/bin/track2 batch run --batch-id <mã batch> --agent-import-path t2_harness.agent:T2Agent -n 2
```

Xem tiến độ:

```bash
python3 <thư mục kho>/bench/tien_do.py jobs/<mã batch>
```

## Test

Test chạy ngoại tuyến, không gọi model. Chạy từ gốc kho, bằng Python của kit có thêm `openpyxl` và `pypdf`:

```bash
PYTHONPATH=src python -m unittest discover -s tests -t . -p 'test_*.py'
```
