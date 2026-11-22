# Báo cáo kiểm thử triển khai — 2026-11-17

Kết quả cuối: **aggregate PASS, exit 0**. Đây là bằng chứng unit tests và giao thức MCP thật hoạt động. **Chưa đạt live AE/Premiere**: bridge có kết nối HTTP nhưng chưa có panel/plugin đang kết nối; live Premiere đã thử và FAIL rõ ràng với `disconnected`.

## Lệnh đã chạy và kết quả

Từ root repo trên Windows:

```powershell
python scripts/adobe.py test
```

Runner đã thực sự chạy các suite sau, không có suite unittest 0 test:

| Suite | Kết quả |
|---|---|
| CLI operational contracts — `python -m unittest discover -s tests -p test_*.py` | 6/6 PASS |
| Core bridge/client — `python -m unittest discover -s core -p test_*.py` | 15/15 PASS |
| AE MCP schemas/dispatch — `python -m unittest discover -s aftereffects/tests -p test_*.py` | 3/3 PASS |
| Photoshop Python runtime/bridge — `python -m unittest discover -s photoshop -p test_*.py` | 18/18 PASS |
| Premiere SDK schemas — `uv run --script premiere/test_server.py` | PASS, 8 tool schemas qua stdio thật |
| AE adapter/panel — `node --test aftereffects/tests/adapter.test.cjs` | 11/11 PASS |
| Premiere UXP dispatcher/client — `node --test premiere/tests/plugin.test.js` | 16/16 PASS |
| Photoshop UXP dispatcher/client — `node --test photoshop/uxp-plugin/tests/plugin.test.js` | 12/12 PASS |
| MCP SDK integration — `uv run --script scripts/mcp_smoke.py` | PASS cho cả ba app |

Tổng unit tests: **42 Python + 39 Node = 81 PASS**; thêm Premiere schema protocol và ba phiên MCP integration thật. Các unit test adapter mô phỏng API Adobe, không phải kiểm thử host live.

## MCP integration thật

Dùng Python MCP SDK `mcp==1.30.0`, SDK client khởi động server subprocess bằng uv/stdin/stdout, gọi `initialize` rồi `tools/list`. Protocol version thương lượng: `2025-11-25`.

| App | Tools | Kết quả đọc |
|---|---|---|
| After Effects | 9 | `aftereffects_session_info` trả lỗi có cấu trúc `disconnected` đúng kỳ vọng của protocol smoke |
| Premiere | 8 | `premiere_session_info` trả lỗi có cấu trúc `disconnected` đúng kỳ vọng của protocol smoke |
| Photoshop | 25 | Initialize/list PASS; không gọi COM và không sửa tài liệu |

Protocol smoke dùng server và SDK thật, không thay bằng stub. PASS disconnected xác nhận cơ chế lỗi hoạt động; không có nghĩa Adobe đã chạy thành công một lệnh.

## Cập nhật xác minh — 2026-11-19

Lượt hiện tại chạy `python scripts/adobe.py test` và kết thúc `PASS aggregate`:

| Suite | Kết quả |
|---|---|
| CLI operational contracts | 10/10 PASS, gồm phát hiện Premiere nhiều phiên bản |
| Core bridge/client | 15/15 PASS |
| AE MCP schemas/dispatch | 3/3 PASS |
| Photoshop Python runtime/bridge | 30/30 PASS, gồm batch preview 360 |
| Premiere SDK schemas | 8 tool schemas qua SDK stdio thật, PASS |
| AE adapter/panel | 11/11 PASS |
| Premiere UXP dispatcher/client | 16/16 PASS |
| Photoshop UXP dispatcher/client + read-info | 29/29 PASS |
| MCP SDK integration | AE 9, Premiere 8, Photoshop 26 tools; PASS |

Tổng hiện tại: **58 Python + 56 Node = 114 unit tests PASS**, cộng schema/protocol checks. Đây không phải live acceptance cho thao tác host.

Doctor nhận diện executable thực tế `D:/Default_app/Adobe Premiere Pro 2027/Adobe Premiere Pro.exe` (`exists: true`), thay cho đường dẫn Premiere 2026 hard-code trước đó. Tại thời điểm kiểm tra, bridge AE và Premiere chưa reachable và plugin chưa kết nối; UXP Developer Tool chưa phát hiện. Vì vậy chưa có live acceptance AE/Premiere mới. Photoshop live gần nhất vẫn là lần đọc session ngày 2026-11-17 ở trên; lượt hiện tại không chạy Photoshop live.

Photoshop preview 360 mới có test mock cho input, output tồn tại, dừng batch khi cảnh sau lỗi và giữ file preview cảnh đã hoàn tất. Chưa xác minh xử lý/render trực tiếp trên Photoshop trong lượt này.

## Live Photoshop bổ sung sau aggregate

```powershell
python -m unittest discover -s tests -v
uv run --script scripts/mcp_smoke.py --app photoshop --live
```

Focused operational tests: **8/8 PASS**, gồm hai regression tests mới cho hợp đồng `success/is_running/version`, phản hồi MCP lỗi và unwrap lỗi do smoke sở hữu mà không lộ nội dung lỗi bên ngoài. Đây là lượt focused bổ sung; không gộp sai thành một lần aggregate 83 tests chưa thực chạy.

Live Photoshop: **exit 0**, kết quả quan sát thực:

```text
PASS photoshop: SDK initialize (2025-11-25), tools/list (25 tools), photoshop_get_session_info live read-only; version 28.0.0; success/is_running/version checks passed
```

Server báo Photoshop chưa chạy và khởi động app qua COM, sau đó gọi tool đọc session trên host thật. Smoke có timeout tổng 90 giây, kiểm tra `success: true`, `is_running: true`, phiên bản hợp lệ; không dùng mock để báo live thành công. Không in thông tin tài liệu, tên file, payload session hoặc credential. Không tạo/sửa/lưu/xuất tài liệu. Kết quả chỉ chứng minh đường MCP → COM → đọc session trên Photoshop 28.0.0; chưa chứng minh tính năng ghi hoặc UXP Photoshop.

## Live và triển khai thực tế AE/Premiere

```powershell
uv run --script scripts/mcp_smoke.py --app premiere --live
```

Kết quả **exit 1**, thông báo:

```text
FAIL: LIVE FAIL premiere: disconnected; start bridge and load panel/plugin
```

Doctor được chạy bằng `python scripts/adobe.py doctor --json` sau khi lead khởi động hai bridge:

| Hạng mục | Quan sát |
|---|---|
| Bridge AE 8767 | `token_present: true`, `reachable: true`, `plugin_connected: false` |
| Bridge Premiere 8768 | `token_present: true`, `reachable: true`, `plugin_connected: false` |
| Manifest AE, Premiere, Photoshop | Cả ba parse hợp lệ |
| Premiere | 26.0.1, executable `D:/Default_app/Adobe Premiere Pro 2026/Adobe Premiere Pro.exe` tồn tại |
| Photoshop | 28.0.0.20 qua uninstall registry |
| After Effects | Chưa được phát hiện trong registry Adobe/hai gốc được phép |
| UXP Developer Tool | Chưa được phát hiện qua registry và các executable mục tiêu |
| Công cụ | uv 0.12.15, Python 3.11.9, Node 24.19.0, ffmpeg/ffprobe 9.0.1 có sẵn |

Lead đã copy panel AE vào target CEP được chỉ định bằng installer, **không bật debug**, và tạo cấu hình MCP/doctor cục bộ trong thư mục runtime được gitignore. Copy panel chưa đủ để chạy live khi host AE chưa được phát hiện. Không có token hoặc payload dự án trong báo cáo này.

Để hoàn tất live Premiere: cài UDT 2.2+; bật developer mode trong Premiere và restart; UDT Add manifest, Load & Watch rồi mở panel, nhập token riêng và Connect. Sau đó chạy lại lệnh `--live`. AE cần host được cài/khởi chạy, cho phép panel theo hướng dẫn triển khai, mở panel và Connect. Chỉ coi live đạt khi `session_info` thành công từ plugin thực.

Chưa chạy scratch suite ghi/import/export trên Adobe host trong lượt kiểm thử này. Không có cam kết mọi thao tác ghi đã kiểm chứng live. Xem [quy trình kiểm thử](TESTING.md) và [triển khai](DEPLOYMENT.md) để hoàn thành các điều kiện còn thiếu.

## Cập nhật xác minh — 2026-11-22

Kết quả tổng thể lượt xác minh sau nâng cấp R1/R2 và M6:
- `python scripts/adobe.py test`: **PASS aggregate, exit 0** (**136 Python + 96 Node = 232 unit tests PASS**, cộng Premiere SDK schema check và 3 phiên MCP SDK stdio thật).
- `uv run --with mcp==1.30.0 --with comtypes==1.5.0 python tests/e2e/run_e2e.py --json`: **353/353 PASS**, 0 failures, 0 errors, 0 skipped (570.304s; Tier 1: 159, Tier 2: 157, Tier 3: 37).
- Live Photoshop 2027 (`28.0.0.20` via COM): **PASS toàn bộ 3 bộ live** (`mcp_smoke.py --app photoshop --live`, `tests/e2e/run_e2e.py --live-ps --module ps_live -v` 14/14, `photoshop/live_smoke_ps.py` 11/11 + teardown safety trên phiên Photoshop sạch độc lập).
- **Chưa có live acceptance AE/Premiere**: tuy `doctor` phát hiện đủ cả 3 binary cài đặt, chưa có plugin CEP/UXP nào đang kết nối live vào bridge.

### 1. Tổng hợp `python scripts/adobe.py test`

| Suite | Kết quả |
|---|---|
| CLI operational contracts — `python -m unittest discover -s tests -p test_*.py` | 13/13 PASS |
| Core bridge/client — `python -m unittest discover -s core -p test_*.py` | 36/36 PASS |
| AE MCP schemas/dispatch — `python -m unittest discover -s aftereffects/tests -p test_*.py` | 7/7 PASS |
| Premiere MCP schemas/dispatch — `python -m unittest discover -s premiere/tests -p test_*.py` | 5/5 PASS |
| Photoshop Python runtime/bridge/boundary — `python -m unittest discover -s photoshop -p test_*.py` | 75/75 PASS |
| Premiere SDK schemas — `uv run --script premiere/test_server.py` | PASS, 18 tool schemas qua stdio thật |
| AE adapter/panel — `node --test aftereffects/tests/adapter.test.cjs` | 19/19 PASS |
| Premiere UXP dispatcher/client — `node --test premiere/tests/plugin.test.js` | 35/35 PASS |
| Photoshop UXP dispatcher/client + read-info — `node --test photoshop/uxp-plugin/tests/plugin.test.js photoshop/uxp-plugin/tests/read-info.test.js` | 42/42 PASS |
| MCP SDK stdio integration — `uv run --script scripts/mcp_smoke.py` | AE 20 tools (`disconnected`), Premiere 18 tools (`disconnected`), Photoshop 51 tools (`COM operations not invoked`); PASS |

### 2. Bộ E2E độc lập (`tests/e2e/run_e2e.py --json`)

| Chỉ số | Kết quả quan sát |
|---|---|
| Tổng số test (non-live) | 353/353 PASS (`failures: 0`, `errors: 0`, `skipped: 0`) |
| Phân bổ tier | Tier 1: 159, Tier 2: 157, Tier 3: 37 |
| Nhóm tính năng | F1.1–F1.5 (80), F2.1–F2.13 (163), F3.1–F3.2 (32), F4.1–F4.3 (45), F5.1–F5.3 (43), F6.1–F6.3 (48 — đếm theo tag F*, một số test mang nhiều FEATURE tag) |

### 3. Live Photoshop 2027 (`28.0.0.20`, COM)

| Kiểm tra | Kết quả | Ghi chú |
|---|---|---|
| `uv run --script scripts/mcp_smoke.py --app photoshop --live` | PASS (exit 0) | SDK `2025-11-25`, 51 tools, version `28.0.0` |
| `uv run --with mcp==1.30.0 --with comtypes==1.5.0 python tests/e2e/run_e2e.py --live-ps --module ps_live -v` | 14/14 PASS (61.879s) | Chạy từ F2.1–F2.13 trên tài liệu scratch tạm; 0 tài liệu sót lại |
| `uv run --script photoshop/live_smoke_ps.py` | 11/11 PASS (`G0`–`G10`) | Chạy trên phiên Photoshop 2027 sạch độc lập; `[PASS] Teardown safety verified: pre-existing docs/prefs intact, 0 scratch docs open` (`bg_rgb` trước/sau `[0, 0, 0]`) |

Sửa lỗi trọng yếu đã kiểm chứng live:
- Ràng buộc ranh giới MCP (`photoshop/server.py`): dùng `_NumInt`, `_NumFloat`, `_NumIntOrFloat` (Pydantic `StrictInt`/`StrictFloat`) để chặn `bool` và giữ `int` cho `smooth` (`photoshop_modify_selection`).
- Photoshop 2027 `photoshop_create_shape_layer`: Action Manager `contentLayer` bỏ qua `cTID("Nm  ")`, nên gán `if (ARGS.name) d.activeLayer.name = ARGS.name;` sau `executeAction`.
- Photoshop 2027 `photoshop_composite_object`: bảo vệ layer ám màu `BlendMode.COLORBLEND` khi tài liệu là `DocumentMode.GRAYSCALE` hoặc `DocumentMode.BITMAP`.

### 4. Trạng thái host & công cụ (`python scripts/adobe.py doctor --json`)

| Hạng mục | Quan sát thực tế (2026-11-22) |
|---|---|
| Photoshop 2027 (`28.0.0.20`) | `D:/Default_app/Adobe Photoshop 2027/Photoshop.exe` (`exists: true`); bridge 8766 `token_present: true`, `reachable: false`, `plugin_connected: false` |
| After Effects 2026 (`26.5`) | `D:/Default_app/Adobe After Effects 2026/Support Files/AfterFX.exe` (`exists: true`); bridge 8767 `token_present: true`, `reachable: false`, `plugin_connected: false`; `ae_cep`: `installed: true`, `in_sync: false`, `csxs_key: CSXS.12`, `player_debug_mode_enabled: false` |
| Premiere Pro 2027 (`27.0`) | `D:/Default_app/Adobe Premiere Pro 2027/Adobe Premiere Pro.exe` (`exists: true`); bridge 8768 `token_present: true`, `reachable: false`, `plugin_connected: false`; `uxp_developer_tool.detected: false` |
| Công cụ hệ thống | `uv 0.12.15`, Python `3.11.9`, Node `24.19.0`, `ffmpeg/ffprobe 9.0.1` |
