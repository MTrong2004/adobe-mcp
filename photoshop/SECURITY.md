# Ranh giới bảo mật Photoshop MCP (`photoshop/server.py`)

`photoshop/server.py` chạy dưới quyền tài khoản Windows cục bộ của người dùng thông qua giao thức MCP stdio và điều khiển Adobe Photoshop qua COM (`Photoshop.Application`).

## 1. Mô hình tin cậy (Trusted Local Agent Boundary)

- Máy chủ MCP Photoshop được thiết kế cho **tác nhân cục bộ đáng tin cậy (trusted local agent)** chạy trên cùng máy trạm với người dùng.
- Công cụ `photoshop_execute_jsx` gọi `DoJavaScript` qua COM để thực thi mã ExtendScript/JSX tùy ý bên trong Photoshop. ExtendScript có thể thao tác tài liệu đang mở cũng như đọc/ghi file cục bộ qua `File` / `Folder` theo quyền hệ điều hành của người dùng.
- Chỉ giữ `photoshop_execute_jsx` hoạt động khi MCP client, prompt, và nguồn dữ liệu đầu vào đều đáng tin cậy.

## 2. Chế độ hạn chế: `PS_DISABLE_RAW_JSX=1`

Khi cần khóa khả năng chạy ExtendScript tùy ý (ví dụ môi trường tự động hóa chỉ dùng công cụ định sẵn hoặc xử lý prompt ít tin cậy hơn), đặt biến môi trường `PS_DISABLE_RAW_JSX=1` trong cấu hình MCP server của client:

```json
{
  "mcpServers": {
    "photoshop": {
      "command": "uv",
      "args": ["run", "--script", "C:/Users/trong/VS Code/adobe-mcp/photoshop/server.py"],
      "env": {
        "PS_DISABLE_RAW_JSX": "1"
      }
    }
  }
}
```

Hành vi khi bật `PS_DISABLE_RAW_JSX=1`:
- `photoshop_execute_jsx` vẫn được đăng ký trong danh sách tool (giữ ổn định schema 51 công cụ COM của MCP), nhưng bị chặn ngay ở đầu hàm trước khi kiểm tra tham số hoặc gọi COM/`PS`.
- Mọi lời gọi `photoshop_execute_jsx` trả về lỗi có cấu trúc:
  `{"success": False, "error": "photoshop_execute_jsx is disabled (PS_DISABLE_RAW_JSX=1). Use dedicated photoshop_* tools instead.", "code": "raw_jsx_disabled"}`
- Không khởi động Photoshop và không chạm vào COM khi công cụ bị chặn.
- Toàn bộ 50 công cụ `photoshop_*` chuyên biệt còn lại (đã kiểm tra kiểu dữ liệu qua `core/schemas.py`, giới hạn tham số và đường dẫn) vẫn hoạt động bình thường.
- Bỏ biến `PS_DISABLE_RAW_JSX` hoặc đặt `PS_DISABLE_RAW_JSX=0` để khôi phục `photoshop_execute_jsx`.

## 3. So sánh COM và cầu nối UXP (`PS_UXP_ENABLED=1`)

- **COM mặc định**: hỗ trợ đầy đủ 51 công cụ (bao gồm `photoshop_execute_jsx` nếu chưa đặt `PS_DISABLE_RAW_JSX=1`), có thể tự khởi động `Photoshop.exe` khi thực thi lệnh.
- **UXP thử nghiệm (`PS_UXP_ENABLED=1`)**: giao tiếp qua HTTP loopback `127.0.0.1:8766` với header Bearer token (`bridge-token.txt` / `.runtime/photoshop-token.txt` hoặc biến `PS_UXP_TOKEN`), **không** cung cấp endpoint thực thi JavaScript tùy ý và chỉ cho phép các operation trong allowlist (xem [UXP-SETUP.md](./UXP-SETUP.md)).

## 4. Khuyến nghị vận hành

- Không chạy Photoshop hoặc MCP server với quyền Administrator nếu không cần thiết.
- Không chia sẻ token UXP hoặc đưa các file trong `.runtime/` vào Git hay log/chat.
- Không expose MCP stdio hoặc cổng loopback `127.0.0.1:8766` ra mạng ngoài.
- Khi cần quy trình tự động an toàn hơn trên tài liệu nhạy cảm, luôn bật `PS_DISABLE_RAW_JSX=1` và thao tác trên bản sao tài liệu.
