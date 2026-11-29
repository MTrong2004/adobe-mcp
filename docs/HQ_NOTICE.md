<!-- hq:notice:start -->
# Thông báo Kiến trúc & Quy tắc Headquarters (`headquarters`)

*Phiên bản: 2026-11-30 | Nguồn điều phối trung tâm: `C:\Users\trong\VS Code\headquarters`*

Từ ngày 2026-11-30, toàn bộ dự án của hệ sinh thái được điều phối qua **Headquarters (`headquarters`)**:

1. **Bộ nhớ & Quy tắc chung (`~/.ai-kit` → `headquarters/kit`):**
   - `C:\Users\trong\.ai-kit\OWNER_RULES.md` (trỏ junction về `headquarters/kit/OWNER_RULES.md`) vẫn là nguồn chân lý chung cho **tất cả** agent (Antigravity/Gemini, Claude Code, Codex, Copilot).
   - Mọi điều cấm chung, phong cách thiết kế chung, hoặc thay đổi quy trình đều cập nhật tại file trên — **không tự tạo bản sao quy tắc chung** trong repo con.
2. **Ranh giới Git & Auto-Push (quan trọng):**
   - **Repo sản phẩm này vẫn giữ nguyên luật cũ:** CHỈ commit cục bộ cho từng thay đổi độc lập, **tuyệt đối KHÔNG tự `git push`** khi chủ dự án chưa yêu cầu rõ ràng trong lượt đó.
   - Ngoại lệ `auto-commit & auto-push` qua `headquarters/scripts/hq_autopush.ps1` **chỉ áp dụng riêng cho repo `headquarters`** (Private Repo sao lưu kiến trúc, ticket và bản sao lưu khóa mã hóa).
3. **Bản đồ hệ sinh thái, Tickets & Công cụ dùng chung:**
   - Tra cứu bản đồ dự án & kiến trúc toàn phần: `headquarters/docs/ECOSYSTEM_MAP.md`, `headquarters/docs/GOVERNANCE_STANDARD.md`.
   - Giao/nhận việc xuyên dự án (tickets): `headquarters/tickets/` (hoặc chạy `powershell -NoProfile -File "C:/Users/trong/VS Code/headquarters/hq.ps1" tickets list`).
   - Lưu trữ & dùng chung API key / tạo media / hỏi Copilot: luôn dùng `C:\Users\trong\VS Code\API-Media` (Secret Vault & CLI), không nhân bản key ra `.env` rời.
4. **Quy tắc riêng của repo này:**
   - Tiếp tục tuân thủ `AGENTS.md` và hệ thống memory hiện có của repo này (`mem.mjs` của `ai-kit` hoặc công cụ memory riêng của repo nếu có).
<!-- hq:notice:end -->
