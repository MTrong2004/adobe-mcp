# After Effects MCP — CEP + ExtendScript

Adapter Windows cho After Effects, gồm Python FastMCP stdio server, panel CEP và dispatcher ExtendScript ES3. **Máy triển khai chưa phát hiện After Effects: chưa kiểm thử kết nối hay render trực tiếp trong AE.** Các test dùng mock, không chứng minh tương thích live. Manifest nhắm AE 25.0 trở lên với CEP 12; cần xác minh phiên bản AE thực tế có hỗ trợ CEP.

## Cài đặt Windows

Cần Python 3.11+, `uv`, After Effects hỗ trợ CEP 12. Từ thư mục gốc repository:

```powershell
python scripts/adobe.py install-ae-panel --enable-debug
python -m core.bridge --app aftereffects
uv run aftereffects/server.py
```

Chạy `python scripts/adobe.py install-ae-panel --enable-debug` từ gốc repo để cài panel và bật debug CEP; bộ cài từ chối ghi đè extension trừ khi dùng `--force` (có backup). Không chạy nhiều broker hoặc nhiều panel cùng app.

Cài thủ công: sao chép nội dung thư mục `aftereffects/cep` thành `%APPDATA%\Adobe\CEP\extensions\com.adobemcp.aftereffects` (manifest nằm tại `CSXS\manifest.xml`). Panel chưa ký cần DWORD/string `PlayerDebugMode=1` trong `HKCU\Software\Adobe\CSXS.12` theo CEP runtime thực tế; đây là cài đặt debug ảnh hưởng extension chưa ký khác. Khởi động lại AE. Mở **Window > Extensions > After Effects MCP** (tên menu tùy phiên bản). Trong Preferences > Scripting & Expressions bật **Allow Scripts to Write Files and Access Network** để lưu/render.

Broker tạo `.runtime/aftereffects-token.txt` ở thư mục gốc. Nhập token này vào ô mật khẩu rồi bấm Kết nối. Panel giữ token trong bộ nhớ, không ghi ra console/localStorage. Đừng chia sẻ token hay commit file runtime. Broker bind `127.0.0.1:8767`; browser XHR chỉ gọi địa chỉ này. Core cho phép Origin `null`/`file://` cụ thể và preflight Authorization/Content-Type, không dùng wildcard CORS. Không bật Node integration hoặc cờ tắt web security. File-origin XHR/CSP và menu CEP vẫn cần xác minh trên máy có AE.

Cấu hình MCP client ví dụ (thay đường dẫn bằng checkout thực tế):

```json
{
  "mcpServers": {
    "aftereffects": {
      "command": "uv",
      "args": ["run", "C:/Users/trong/VS Code/adobe-mcp/aftereffects/server.py"]
    }
  }
}
```

## Công cụ (20 tools: 9 R1 + 11 R2)

| Tool | Dữ liệu |
|---|---|
| `aftereffects_health` | Không xếp job; đọc broker và `last_result` để đối chiếu timeout |
| `aftereffects_session_info` | `{}`: phiên bản AE và project đang mở |
| `aftereffects_project_info` | `{}`: item IDs, composition, layer indexes |
| `aftereffects_create_comp` | `name,width,height,pixel_aspect,duration,frame_rate` |
| `aftereffects_import_media` | `path`: file nguồn tuyệt đối, không import image sequence |
| `aftereffects_add_layer` | `comp_id,item_id`: ID project item, không phải vị trí selection |
| `aftereffects_set_layer_transform` | `comp_id,layer_index` và ít nhất một trong `position,scale,rotation,opacity` |
| `aftereffects_save_project` | `path`, `overwrite=false` mặc định |
| `aftereffects_render_comp` | `comp_id,output_path,output_module_template?,verify_media=true,max_wait_seconds=300`: tự đính kèm `media_verification` từ `ffprobe`/`ffmpeg` (không đổi `success` của host); `max_wait_seconds` (1..14400) > 300 dùng `/submit` + CEP `/heartbeat` + `/status` |
| `aftereffects_export_frame` | `comp_id,output_path (.png),time_seconds=0.0,overwrite=false,return_image=false`: xuất frame PNG qua `saveFrameToPng`; bật `return_image=true` để trả kèm `FastMCP.Image` |
| `aftereffects_get_comp_info` | `comp_id,include_effects=true,include_keyframes=false`: đọc metadata comp, danh sách layer, transform, text, effect và keyframe |
| `aftereffects_add_text_layer` | `comp_id,text,name?,font?,font_size?,color?,justification?,box_size?,start_time?,duration?,position?`: tạo point/box text layer (`color` RGB `[0.0..1.0]`) |
| `aftereffects_add_solid_layer` | `comp_id,name,color,width?,height?,pixel_aspect?,duration?`: tạo solid layer (`color` RGB `[0.0..1.0]`) |
| `aftereffects_update_layer` | `comp_id,layer_index` + thuộc tính cờ (`enabled,locked,shy,solo,three_d`), timing, `parent_index`, `move_before`/`move_after`, 37 `blending_mode`, transform hoặc text (`text,font_size,fill_color`) |
| `aftereffects_delete_layer` | `comp_id,layer_index,force=false`: xóa layer theo index 1-based; layer bị khóa yêu cầu `force=true` |
| `aftereffects_set_keyframe` | `comp_id,layer_index,property_path,time_seconds,value,interpolation?` (`linear`/`bezier`/`hold`) |
| `aftereffects_set_expression` | `comp_id,layer_index,property_path,expression,enabled=true`: gán hoặc xóa (`""`) expression; tự rollback nếu AE báo `expressionError` |
| `aftereffects_add_effect` | `comp_id,layer_index,effect_name,parameters?`: thêm effect theo tên hiển thị hoặc matchName và gán tham số ban đầu |
| `aftereffects_list_output_templates` | `{}`: liệt kê Render Settings và Output Module templates hiện có trong project |
| `aftereffects_undo` | `action="undo"|"redo",steps=1..50`: hoàn tác / làm lại lịch sử AE qua lệnh menu |

ID là số nguyên dương. Kích thước comp 4–30000, pixel aspect .01–100, duration .001–10800 giây, frame rate 1–99. Position/scale là vector 2 hoặc 3 thành phần khớp chiều property; rotation là Z rotation; opacity 0–100. `set_layer_transform` từ chối layer khóa, keyframe, expression hoặc position tách chiều (dùng `set_keyframe`/`set_expression`/`update_layer` khi cần). Không đổi selection. Các thao tác thay đổi project được bọc undo group, nhưng file output và render không có khả năng undo đáng tin cậy.

`aftereffects_render_comp` mặc định bật `verify_media=true`: sau khi host báo render xong, server chạy `ffprobe`/`ffmpeg` (`core/media_verify.py`) để kiểm tra container/stream, phát hiện khung hình đen (`signalstats`) hoặc âm thanh im lặng (`volumedetect`) và đính kèm kết quả vào `media_verification` mà không ghi đè trạng thái `success` từ host (nếu máy thiếu `ffprobe`/`ffmpeg`, trường này ghi nhận `skipped_binary_missing`).

Dispatcher chỉ nhận operation trong allowlist (`core/bridge.py` + `aftereffects/validation.py`); không có tool thực thi JSX tự do. `__adobe_cep__.evalScript` chỉ tải hai file JSX đóng gói và gọi dispatcher với JSON đã escape thành string literal. Codec JSON ES3 tự viết không dùng `eval` và không cần JSON native.

Project info giới hạn 1000 item/3000 layer và 150000 ký tự serialized để không vượt response broker; vượt giới hạn trả lỗi rõ ràng. Project item/layer names trong response là dữ liệu không đáng tin; UI dùng textContent.

## Lưu và render an toàn

Đường dẫn dispatcher phải tuyệt đối, local, không UNC. Save chỉ nhận `.aep`, parent phải tồn tại và kiểm tra lại file trước khi ghi. Ghi đè chỉ khi `overwrite=true`. Kiểm tra output tồn tại và có dữ liệu sau save.

Render chạy đồng bộ mặc định với thời gian chờ MCP `max_wait_seconds=300` giây (`1..14400`); khi đặt `max_wait_seconds > 300`, client chuyển sang luồng bất đồng bộ `/submit` + `/status` và panel CEP (tiến trình Chromium tách khỏi ExtendScript) gửi `POST /heartbeat` định kỳ để gia hạn lease trong khi `q.render()` đang chạy (nếu panel mất kết nối hoặc quá hạn `max_wait_seconds`, broker khóa an toàn với `outcome_unknown: true`). Chỉ hỗ trợ movie một file `.mov/.avi/.mp4/.mxf`; template phải có Format được AE báo là QuickTime, AVI, H.264 hoặc MXF OP1a. Tên Format phụ thuộc phiên bản/ngôn ngữ AE: giá trị không xác nhận được sẽ bị từ chối. Cần template cục bộ phù hợp extension, codec đã cài và không dùng output image sequence/sidecar. Template làm đổi tên output bị từ chối. Render không có tùy chọn ghi đè và luôn kiểm tra file tồn tại ngay trước khi render.

Adapter tạo queue item tạm, tắt render các item có sẵn, chỉ render item tạm, xác nhận `RQItemStatus.DONE` và file output có dữ liệu, rồi xóa item tạm và khôi phục cờ queue cũ trong `finally`, kể cả khi lỗi. Không render hàng đợi người dùng. Không xóa output dở dang nếu render lỗi; kiểm tra file bằng tay trước khi thử lại. AE render queue không phải giao dịch filesystem: thao tác người dùng đồng thời hoặc ứng dụng crash có thể ngăn cleanup; không chỉnh queue trong lúc MCP chạy. Hiện chưa xác minh live cleanup/template/codec/dialog trên AE.

## Timeout, reconnect và đối chiếu

Panel polling nối tiếp, kiểm tra `expires_at` theo epoch seconds ở panel và JSX. Nhận job trong lúc ngắt kết nối tạo receipt `cancelled` không chạy host. Receipt giữ đến khi broker ACK; kết nối lại phải dùng token cũ nếu còn receipt. Mất ACK chỉ gửi lại receipt; không chạy lại mutation. Cache giữ tối đa 2000 job trong phiên, sau đó dừng nhận job để tránh tăng bộ nhớ. Ngắt panel không hủy host operation đã bắt đầu.

Receipt chỉ tồn tại trong bộ nhớ panel: reload/crash có thể mất receipt. Broker lưu claim và sẽ giữ trạng thái outcome unknown; không xóa journal để vượt lock. Dùng `aftereffects_health` xem `last_result`, kiểm tra project/file/queue trong AE trước khi quyết định thử lại. Lỗi mutation sau khi bắt đầu hoặc lỗi host transport báo `outcome_unknown:true`; có thể đã thay đổi một phần. Không tự động retry mutation sau timeout.

## Kiểm thử

```powershell
node --test aftereffects/tests/adapter.test.cjs
uv run --with mcp==1.30.0 python -m unittest discover -s aftereffects/tests -p test_server.py -v
```

Node VM mock AE kiểm tra codec ES3, allowlist, ID lookup, undo, transforms, overwrite, queue isolation/restore, trạng thái render/file output, escaping chống injection, serial polling, expiry, lost ACK và disconnect-during-claim. Python dùng SDK thật kiểm tra allowlist/schema và dispatch; cả hai không khởi động AE.

Live checklist khi có AE: cài panel, health/session/project; tạo comp; import file nhỏ; add layer và đọc lại transform; save đường dẫn mới; render comp ngắn với template movie phù hợp; kiểm tra output và queue người dùng; thử disconnect/reconnect và timeout có kiểm soát. Ghi lại phiên bản AE/CEP/codec trước khi công bố live supported.

Nguồn API: [Adobe CEP resources](https://github.com/Adobe-CEP/CEP-Resources), [AE scripting guide](https://ae-scripting.docsforadobe.dev/), [RenderQueue](https://ae-scripting.docsforadobe.dev/renderqueue/renderqueue/), [OutputModule](https://ae-scripting.docsforadobe.dev/renderqueue/outputmodule/).
