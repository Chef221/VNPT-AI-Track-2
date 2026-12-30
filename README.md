# VNPT-AI-Track-2

Harness cho **VNPT AI Hackathon, Track 2: The Builder**. Một agent chạy trên Harbor, tự làm các đề việc văn phòng: xử lý tệp, thao tác trên trang web nội bộ và điều khiển phần mềm qua màn hình.

Mã trong `src/` là bản đã nộp ngày 30/12/2026 và được **95,4 điểm**, cao nhất tới nay. Các bản đã nộp trên bộ public 100 đề:

| Batch | Ngày nộp | Điểm | Mã |
|---|---|---|---|
| `kn0002` | 25/12/2026 | 81,8 | commit `9fcaf39` |
| `kn0003` | 26/12/2026 | 93,7 | commit `1ac764f` |
| `kn0004` | 28/12/2026 | 91,7 | không lưu riêng ở kho này |
| `kn0005` | 30/12/2026 | **95,4** | commit `b0bc27e` |

`kn0005` chạy 1 đề một lần (`-n 1`) để ít bị chặn hạn mức. Các lô trước chạy 2 đề cùng lúc.

## Cách hoạt động

1. **Mở đầu:** đọc sẵn tài liệu, ảnh và trang web đầu tiên của đề. Trang viết tay được đọc riêng từng trang ở cỡ lớn hơn.
2. **Thu dữ liệu:** v-flash tải trọn danh sách, trang chi tiết và tệp đính kèm. Đề đã đủ dữ liệu thì bỏ qua bước này.
3. **Quyết:** v-pro ghi rõ từng quy tắc, viết chương trình, chạy trong vùng tạm rồi chốt.
4. **Chốt và gửi:** harness chép tệp kết quả, gửi từng việc lên ứng dụng một lần, đọc câu trả lời và chỉ làm lại phần thiếu.

Đề màn hình do v-pro lái trực tiếp: nhìn ảnh, gửi chuỗi thao tác, kiểm lại trước nút quan trọng. v-swift chép riêng trạng thái từng dòng để v-pro đối chiếu.

Mỗi đề có 600 giây. Harness dừng ở 560 giây, riêng đề màn hình ở 580 giây.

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
| `goi/` | Thư viện Python mang sẵn, cài được khi máy đề không có mạng |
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

Chấm một batch đã chạy so với bộ đáp án tham khảo của riêng bạn, không gọi model:

```bash
python3 <thư mục kho>/bench/cham.py jobs/<mã batch> <thư mục đáp án>
```

## Test

Test chạy ngoại tuyến, không gọi model. Chạy từ gốc kho, bằng Python của kit có thêm `openpyxl` và `pypdf`:

```bash
PYTHONPATH=src python -m unittest discover -s tests -t . -p 'test_*.py'
```
