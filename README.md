# Trợ lý làm việc văn phòng của đội WhyBeWhy1

Đây là hệ thống đội dùng để thi **VNPT AI Hackathon, Track 2: The Builder**.

Bạn giao cho nó một việc văn phòng bằng tiếng Việt. Nó tự đọc tài liệu, tự tính, rồi tự ghi file, gửi lên web hoặc bấm trên phần mềm. Không cần ai ngồi cạnh. Mỗi việc như vậy gọi là một **đề**, phải xong trong 10 phút.

Mã trong kho này là bản đội chốt để nộp vòng 2. Trên 100 đề public, bản này được **95,4 điểm**.

## Nó làm được việc gì

| Loại việc | Ví dụ |
|---|---|
| File và tài liệu | Đọc hóa đơn chụp ảnh, đối chiếu với bảng Excel, ghi kết quả ra file mới |
| Trang web nội bộ | Mở danh sách đề nghị thanh toán, xem từng cái có đúng quy định không, rồi duyệt hoặc từ chối |
| Phần mềm trên màn hình | Nhìn màn hình, gõ chữ và bấm nút như người dùng thật |

Một đề có thể gồm nhiều loại việc cùng lúc.

## Ai làm phần nào

![Phần mã của đội đứng giữa ba mô hình AI và môi trường của đề](hinh/kien_truc.png)

Cứ hình dung đây là một nhóm bốn người:

- **v-flash đi gom giấy tờ.** Nó nhanh và đọc được nhiều, nên lo việc tìm và tải dữ liệu.
- **v-pro ra quyết định.** Nó đọc quy định, viết chương trình để tính và chọn nút cần bấm.
- **v-swift soát phụ khi có màn hình.** Nó chép lại trạng thái từng dòng trong bảng để v-pro đối chiếu, tránh nhìn nhầm dòng.
- **Phần mã của đội điều phối tất cả.** Ba mô hình AI chỉ nói cần làm gì. Mở file, chạy lệnh, gửi web, bấm nút đều do phần mã làm, và phần mã kiểm lại trước khi làm thật.

Ba mô hình đều do ban tổ chức cung cấp. Hệ thống không gọi thêm AI nào khác.

## Một đề được làm ra sao

Lấy việc duyệt đề nghị thanh toán làm ví dụ:

1. **Đọc trước.** Hệ thống đọc sẵn các file đề cho, kể cả ảnh chụp và bản quét.
2. **Gom cho đủ.** Thiếu gì thì v-flash lên trang web nội bộ tìm và tải về. Đủ rồi thì bỏ qua bước này.
3. **Tính.** v-pro đọc quy định rồi viết một chương trình nhỏ, áp cùng một cách tính cho mọi đề nghị, thay vì tự nhẩm từng cái.
4. **Làm nháp.** Chương trình chạy thử trong một thư mục tạm, chưa đụng gì tới bài thật. v-pro xem kết quả, thấy sai thì sửa, thấy đúng mới chốt.
5. **Làm thật.** Phần mã ghi file, gửi từng việc lên web, rồi đọc xem trang web trả lời gì. Việc nào bị từ chối thì xử lý lại nếu còn giờ.

Đề có màn hình thì không làm nháp được, vì bấm là có hiệu lực ngay. Khi đó v-pro nhìn ảnh màn hình rồi làm từng chuỗi thao tác ngắn. Trước nút quan trọng, một phiên v-pro khác có thể xem lại ảnh, thấy không khớp thì dừng.

![Đường đi của một đề, từ lúc nhận tới lúc xong](hinh/luong_xu_ly.png)

## Những chuyện dễ hỏng và cách phòng

| Sợ chuyện gì | Hệ thống làm gì |
|---|---|
| Gửi nhầm rồi không rút lại được | Làm nháp và kiểm trước, chốt rồi mới gửi |
| Mất kết nối giữa chừng nên gửi trùng | Ghi sổ từng việc trước khi gửi |
| Màn hình đã đổi nên bấm nhầm chỗ | So chỗ sắp bấm với ảnh đã xem, không khớp thì dừng |
| Gọi mô hình quá nhiều nên bị chặn | Chờ rồi gọi lại |
| Sắp hết 10 phút mà chưa chốt | Đề file và web dùng bản nháp chạy được gần nhất |

## Kết quả trên 100 đề public

| | |
|---|---|
| Điểm | **95,4** |
| Số đề tự làm xong trước hạn | 98/100 |
| Thời gian trung bình | 196 giây mỗi đề |
| Token trung bình | khoảng 150.000 mỗi đề |

Đây là số liệu của một lần chạy. Mô hình AI có thể trả lời khác nhau ở mỗi lần, nên chạy lại thì điểm có thể xê dịch.

**Chỗ còn yếu:** quy định có nhiều ngoại lệ thì v-pro thỉnh thoảng vẫn áp sai. Đề màn hình cần nhiều thao tác thì có thể không kịp giờ.

## Tự chạy thử

Bạn cần bộ kit của ban tổ chức. Kho này không kèm kit, đề thi hay key. Làm theo README của kit để cài lệnh `track2` và tạo file `.env.team`, rồi đứng ở thư mục kit mà chạy.

Cho hệ thống biết mã nằm ở đâu:

```bash
export PYTHONPATH=<thư mục kho này>/src
```

Chạy một đề mẫu:

```bash
.venv/bin/track2 run -p tasks/examples/<tên đề> --agent-import-path t2_harness.agent:T2Agent
```

Chạy cả 100 đề, lần lượt từng đề:

```bash
.venv/bin/track2 batch run --batch-id <mã lô> --agent-import-path t2_harness.agent:T2Agent -n 1
```

Mở cửa sổ khác để xem chạy tới đâu:

```bash
python3 <thư mục kho này>/bench/tien_do.py jobs/<mã lô>
```

Mỗi lần chạy đều tốn token của đội. Đừng đưa `.env.team` lên GitHub.

## Trong kho có gì

| Thư mục | Nội dung |
|---|---|
| `src/t2_harness/` | Toàn bộ mã của hệ thống |
| `src/t2_harness/goi/` | Các thư viện Python mang theo, vì máy của đề không có mạng để tải |
| `tests/` | Bộ kiểm tra tự động, không gọi AI nên không tốn token |
| `bench/tien_do.py` | Màn hình xem tiến độ khi chạy nhiều đề |
| `hinh/` | Hai hình trong trang này |

Muốn đọc mã thì bắt đầu từ `agent.py`, rồi tới `desk.py` và `decide.py`:

| File | Lo việc gì |
|---|---|
| `agent.py` | Nhận đề, giữ đồng hồ, chạy vòng lặp chính |
| `desk.py` | Đọc trước tài liệu, chia việc cho bước gom dữ liệu và bước tính |
| `decide.py` | Bước tính: chạy nháp, chốt, rồi làm thật |
| `gather.py` | Tóm tắt dữ liệu đã gom để v-pro đọc |
| `docs.py` | Đọc PDF, ảnh chụp, bản quét |
| `web.py` | Mở trang web, tải danh sách, điền và gửi biểu mẫu |
| `screen.py` | Chụp màn hình, bấm và gõ |
| `gateway.py` | Gọi ba mô hình, chờ khi bị giới hạn |
| `guard.py` | Chặn lệnh ghi hoặc gửi khi chưa tới lúc |
| `history.py` | Rút gọn cuộc trao đổi cho vừa bộ nhớ của mô hình |
| `box.py`, `tools.py`, `trace.py` | Chạy lệnh trong máy của đề, khai báo công cụ, ghi nhật ký |

## Kiểm tra mã

Sửa mã xong thì chạy bộ kiểm tra. Đứng ở thư mục kho này, dùng Python của kit và cài thêm `openpyxl`, `pypdf`:

```bash
PYTHONPATH=src python -m unittest discover -s tests -t . -p 'test_*.py'
```
