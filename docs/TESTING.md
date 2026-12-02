# Kiểm thử và mức độ sẵn sàng

## Xác minh ngày 2026-12-02

- `python scripts/adobe.py test` đạt **322 bài kiểm thử** (222 Python, 100 Node). Kiểm tra MCP stdio thật đạt trên cả ba server với mặc định Photoshop 51, After Effects 20 và Premiere Pro 18 tool.
- Lượt chạy E2E độc lập đạt 351/353. Hai bài còn lại kiểm tra tài liệu cổng Photoshop UXP và việc cô lập Python của uv. Cả hai đều đạt khi chạy lại riêng sau khi sửa.
- Photoshop 28.0.0 qua COM đạt live smoke và **14/14** bài end-to-end trên tài liệu thử. Gói Photoshop giải nén cũng chạy được qua MCP và xuất được JPEG 960 × 540 từ một layer chữ chỉnh sửa được.
- After Effects và Premiere Pro đã qua kiểm tra giao thức và các bài kiểm tra adapter tự động. Chưa xác nhận kết nối live trong hai ứng dụng này.

## Kết quả lịch sử

Lượt xác minh ngày 2026-11-22: `python scripts/adobe.py test` đạt **aggregate exit 0** (136 Python + 96 Node = **232 unit tests PASS**), `premiere/test_server.py` PASS (18 tools), MCP SDK stdio thật PASS cho cả ba app (AE 20 / Premiere 18 / Photoshop 51 tools), và suite E2E độc lập `tests/e2e/run_e2e.py` đạt **353/353 PASS** (0 failures, 0 errors, 0 skipped). Live Photoshop 2027 (`28.0.0`, COM) đã PASS cả `scripts/mcp_smoke.py --app photoshop --live`, `e2e_ps_live` (14/14) và `photoshop/live_smoke_ps.py` (11/11 + teardown an toàn trên phiên Photoshop sạch độc lập). `doctor` phát hiện executable After Effects 2026 (`26.5`) và Premiere Pro 2027 (`27.0`), nhưng bridge/plugin AE và Premiere hiện chưa kết nối live (UDT chưa cài, CEP `in_sync: false` và `player_debug_mode_enabled: false`) nên chưa có live acceptance cho AE/Premiere. Xem [báo cáo lịch sử](TEST-REPORT.md) để phân biệt unit/mock, protocol và live Adobe.

## Lệnh tổng hợp

```powershell
python scripts/adobe.py test
```

Chạy lệnh từ gốc repo. Runner chạy mọi suite Python (`tests`, `core`, `aftereffects/tests`, `premiere/tests`, `photoshop`) trong môi trường `uv` cô lập (`mcp==1.30.0`, kèm `comtypes==1.5.0` cho `photoshop`), không bao giờ tự chạy `tests/e2e/`; script SDK/schema `premiere/test_server.py` được chạy thực sự bằng `uv`. Node `--test` chạy cả suite `.test.js` và `.test.cjs` của panel, sau đó chạy MCP SDK stdio thật cho ba app. Suite Node thiếu hoặc uv thiếu là lỗi; không âm thầm bỏ qua. Nếu cần kiểm tra offline: thêm `--skip-protocol`; kết quả này không chứng minh giao thức MCP. Chạy mặc định khi bridge/plugin AE và Premiere đang ngắt kết nối; nếu panel đang live hãy dùng smoke live riêng.

Bộ kiểm thử E2E độc lập tại `tests/e2e/run_e2e.py` kiểm tra từ đầu đến cuối qua MCP stdio, bridge HTTP và Node worker:

```powershell
uv run --with mcp==1.30.0 --with comtypes==1.5.0 python tests/e2e/run_e2e.py
uv run --with mcp==1.30.0 --with comtypes==1.5.0 python tests/e2e/run_e2e.py --live-ps --module ps_live -v
```

```powershell
python scripts/adobe.py test --skip-protocol
uv run --script scripts/mcp_smoke.py
uv run --script scripts/mcp_smoke.py --app premiere --live
uv run --script scripts/mcp_smoke.py --app aftereffects --live
uv run --script scripts/mcp_smoke.py --app photoshop --live
```

MCP smoke dùng SDK `mcp==1.30.0`, khởi động server con bằng uv/stdin/stdout, thực hiện `initialize`, `tools/list`. AE/Premiere gọi `*_session_info` không sửa tài liệu và kiểm tra lỗi có cấu trúc `disconnected` ở chế độ mặc định. Không dùng stub để thay giao thức. Photoshop mặc định chỉ initialize/list để tránh tự khởi động qua COM. Khi chỉ định `--app photoshop --live`, smoke gọi tool thật `photoshop_get_session_info`, có thể khởi động Photoshop, bắt buộc `success: true`, `is_running: true` và phiên bản app hợp lệ; chỉ in phiên bản/các kiểm tra đã qua, không in danh sách tài liệu. Mỗi phiên có timeout tổng 90 giây. `--live` AE/Premiere bắt buộc tool trả `success: true`; thiếu app/plugin là FAIL, không chuyển thành PASS hay skip. Kết quả không in payload dự án hoặc bearer token.

## Các tầng bằng chứng

| Kiểm tra | Chứng minh | Không chứng minh |
|---|---|---|
| Python/Node unit tests | Validation, hàng đợi, dispatcher, lỗi và hợp đồng CLI theo fixture | API Adobe thực chạy |
| MCP protocol mặc định | SDK thật kết nối server stdio, tool schemas và lỗi disconnected rõ ràng | Plugin đã cài/Load hoặc xử lý job thật |
| Doctor | Công cụ, registry Adobe, manifest, bridge có xác thực, poll gần đây | Lệnh Adobe đã hoàn thành |
| Live session_info | Plugin nhận và trả lệnh đọc trong Adobe | Mọi thao tác ghi/export đã được xác minh |
| Scratch thao tác ghi | Chỉ nghiệp vụ đã thực sự chạy trên host đó | Tất cả tính năng hoặc mọi phiên bản Adobe |

## Scratch suite thủ công

Live After Effects cần panel CEP kết nối. Live Premiere cần plugin được Load qua UDT và kết nối. Để kiểm thử thao tác ghi an toàn: tạo dự án scratch riêng trong Adobe, lưu bản sao vào thư mục cục bộ được chỉ định, chuẩn bị một clip hợp lệ và thư mục xuất ghi được, đóng modal, mở đúng panel và chạy live session_info trước. Sau đó thử lần lượt tạo/import/list/đổi tên/undo/lưu hoặc export đúng các tool của app, quan sát kết quả trực tiếp trong UI, mở file xuất để xác nhận. Ghi lại phiên bản host, tool/args đã bỏ thông tin riêng, file output, quan sát và lỗi. Chưa chạy thì ghi “chưa kiểm thử”, không gán PASS.

Nếu cần media nhỏ hoàn toàn cục bộ, dùng ffmpeg, không gọi dịch vụ tạo media:

```powershell
ffmpeg -f lavfi -i "testsrc2=size=320x180:rate=24" -t 2 -c:v libx264 -pix_fmt yuv420p "C:/scratch/adobe-mcp-test.mp4"
ffprobe -v error -show_format -show_streams -of json "C:/scratch/adobe-mcp-test.mp4"
```

Tự tạo `C:/scratch` trước và chọn tên file mới; ffmpeg không ghi đè nếu chưa xác nhận. Các lệnh này chỉ tạo/đọc fixture cục bộ, không chứng minh import/export Adobe. Không chạy scratch suite trên dự án sản xuất đang mở. Khi timeout có `outcome_unknown`, kiểm tra app trước khi gọi lại; tuyệt đối không retry thao tác ghi tự động.
