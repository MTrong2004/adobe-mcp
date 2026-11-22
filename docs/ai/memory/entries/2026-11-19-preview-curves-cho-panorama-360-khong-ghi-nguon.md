---
type: decision
date: 2026-11-19
title: "Preview Curves cho panorama 360 không ghi nguồn"
files: ["photoshop/server.py", "photoshop/test_server_runtime.py", "photoshop/README.md"]
tags: [decision, memory]
---

# Preview Curves cho panorama 360 không ghi nguồn

## Tóm tắt
Thêm MCP COM preview JPEG trên bản sao của PSD 2:1 bằng cách giảm opacity của đúng một adjustment Curves đang hiện, khớp tên chính xác.

## File liên quan
- `photoshop/server.py`
- `photoshop/test_server_runtime.py`
- `photoshop/README.md`

## Quyết định
- Giữ preview tách riêng, không sửa nguồn; kiểm tra JPEG và SHA256 nguồn khi pilot.

## Bài học
- Giảm low-key Curves nâng cả midtone và highlight; có thể làm rõ lỗi mask bầu trời, tăng chênh đường nối và vẫn không cứu được vùng tối cục bộ. Duyệt cảnh đại diện trước khi batch.
