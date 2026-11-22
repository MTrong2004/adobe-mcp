# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "mcp==1.30.0",
#     "comtypes==1.5.0",
# ]
# [tool.uv]
# exclude-newer = "2026-11-15T00:00:00Z"
# ///
"""MCP server điều khiển Photoshop qua COM (Windows).

Khác bản gốc photoshop-mcp-server 0.1.14:
- Khoá phiên bản toàn bộ thư viện (khối script ở trên + exclude-newer).
- Mọi toạ độ / kích thước tính bằng pixel, không phụ thuộc đơn vị thước của Photoshop.
- Mỗi lệnh chạy bằng một script JSX duy nhất -> nhanh; mỗi lệnh sửa file là 1 bước Undo.
- Tự nối lại khi Photoshop khởi động lại; tự đợi khi Photoshop đang bận; có giới hạn thời gian.
- Giữ nguyên tên + tham số 9 công cụ cũ, thêm công cụ layer / mask / vùng chọn / xuất ảnh / undo.

Chạy: uv run --script server.py
Biến môi trường: PS_MCP_TIMEOUT (giây, mặc định 120), PS_DISABLE_RAW_JSX=1 (tắt photoshop_execute_jsx).
"""

from __future__ import annotations

import asyncio
import concurrent.futures as cf
import json
import math
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Literal, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from core.schemas import (
        NumFloat as _NumFloat,
        NumInt as _NumInt,
        NumIntOrFloat as _NumIntOrFloat,
        reject_bool_num as _reject_bool_num,
    )
except ImportError as exc:  # pragma: no cover - fallback when pydantic is absent
    if getattr(exc, "name", None) in ("core", "core.schemas"):
        raise
    _NumInt = int
    _NumFloat = float
    _NumIntOrFloat = float

try:
    import winreg
except ImportError:  # pragma: no cover - non-Windows
    winreg = None

import comtypes
import comtypes.client
from comtypes import COMError
from mcp.server.fastmcp import FastMCP, Image

LIB = (Path(__file__).with_name("lib.jsx")).read_text(encoding="utf-8")
TIMEOUT = float(os.environ.get("PS_MCP_TIMEOUT", "120"))
PROGID = os.environ.get("PS_PROGID", "").strip() or "Photoshop.Application"
BUSY_RETRY_SECONDS = 15.0

# HRESULT: mất kết nối (Photoshop đã đóng / khởi động lại)
DISCONNECTED = {-2147417848, -2147023174, -2147023170, -2147221251, -2147220995}
# HRESULT: Photoshop đang bận (hộp thoại / đang gõ chữ / script khác đang chạy)
BUSY = {-2147418111, -2147417846}


def log(msg: str) -> None:
    print(f"[photoshop-mcp] {msg}", file=sys.stderr, flush=True)


def _hr(e: BaseException) -> Optional[int]:
    if isinstance(e, COMError):
        return e.hresult
    if isinstance(e, OSError) and getattr(e, "winerror", None) is not None:
        return e.winerror
    return None


def _extract_exe_from_command(cmd: str) -> Optional[str]:
    if not isinstance(cmd, str):
        return None
    s = cmd.strip()
    if not s:
        return None
    if s.startswith('"'):
        end = s.find('"', 1)
        if end > 1:
            return s[1:end]
    m = re.match(r"^(.+?\.exe)(?:\s|$)", s, re.IGNORECASE)
    if m:
        return m.group(1)
    return s.split()[0]


def _progid_version_key(progid: str) -> tuple[int, ...]:
    suffix = progid[len("Photoshop.Application"):].lstrip(".")
    if not suffix:
        return ()
    parts: list[int] = []
    for tok in suffix.split("."):
        try:
            parts.append(int(tok))
        except ValueError:
            parts.append(-1)
    return tuple(parts)


def _discover_photoshop_progids() -> list[dict[str, Any]]:
    if winreg is None:
        return []
    entries: list[dict[str, Any]] = []
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "") as hkcr:
            idx = 0
            while True:
                try:
                    name = winreg.EnumKey(hkcr, idx)
                except OSError:
                    break
                idx += 1
                low = name.lower()
                if low != "photoshop.application" and not low.startswith("photoshop.application."):
                    continue
                clsid: Optional[str] = None
                exe: Optional[str] = None
                exe_exists = False
                try:
                    with winreg.OpenKey(hkcr, f"{name}\\CLSID") as ck:
                        val, _ = winreg.QueryValueEx(ck, "")
                        if isinstance(val, str) and val.strip():
                            clsid = val.strip()
                except OSError:
                    pass
                if clsid:
                    try:
                        with winreg.OpenKey(hkcr, f"CLSID\\{clsid}\\LocalServer32") as lk:
                            cmd, _ = winreg.QueryValueEx(lk, "")
                            exe = _extract_exe_from_command(cmd)
                            if exe:
                                try:
                                    exe_exists = Path(exe).is_file()
                                except OSError:
                                    exe_exists = False
                    except OSError:
                        pass
                entries.append({
                    "progid": name,
                    "clsid": clsid,
                    "exe": exe,
                    "exe_exists": exe_exists,
                })
    except OSError:
        return []
    entries.sort(
        key=lambda item: (
            item["progid"].lower() != "photoshop.application",
            _progid_version_key(item["progid"]),
        ),
        reverse=True,
    )
    return entries


def _format_connect_error(progid: str, exc: BaseException, entries: list[dict[str, Any]]) -> str:
    hr = _hr(exc)
    hr_str = f"0x{hr & 0xFFFFFFFF:08X} ({hr})" if hr is not None else repr(exc)
    hints = {
        -2147221005: "ProgID không hợp lệ hoặc chưa được đăng ký trong Windows Registry.",
        -2147221164: "COM class chưa được đăng ký (cài đặt Photoshop thiếu hoặc hỏng COM registration).",
        -2147024891: "Không đủ quyền truy cập COM (Photoshop đang chạy dưới quyền Administrator khác với MCP?).",
        -2146959355: "Khởi động Photoshop thất bại hoặc đang treo ở hộp thoại khởi động.",
    }
    hint = hints.get(hr, "Kiểm tra Photoshop đã cài đặt đúng và không bị treo ở hộp thoại mở đầu.")
    found = ", ".join(
        f"{e['progid']} -> {e['exe'] or '(no LocalServer32)'} [{'exists' if e['exe_exists'] else 'missing'}]"
        for e in entries[:6]
    ) or "không tìm thấy Photoshop.Application* trong HKCR"
    return (
        f"Không thể kết nối Photoshop COM qua ProgID '{progid}' ({hr_str}): {hint} "
        f"Có thể đặt biến môi trường PS_PROGID (vd Photoshop.Application.210). "
        f"Registry phát hiện: {found}."
    )


class OutcomeUnknownError(RuntimeError):
    """JSX may have changed Photoshop; callers must inspect state before retrying."""


class PS:
    """One COM apartment, one active script, and a bounded admission queue.

    Timeouts include queue wait. A running COM call cannot be cancelled: retain its
    worker and reject dispatch until it finishes, even if its caller has left.
    """

    MAX_WAITERS = 8

    def __init__(self) -> None:
        self._app = None
        self._pool = self._new_pool()
        self._gate = asyncio.Lock()
        self._waiters = 0
        self._pending: cf.Future | None = None
        self._unknown = False

    @staticmethod
    def _new_pool() -> cf.ThreadPoolExecutor:
        return cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="ps-com", initializer=comtypes.CoInitialize)

    def _connect(self):
        explicit = os.environ.get("PS_PROGID", "").strip()
        target_progid = explicit or PROGID
        try:
            return comtypes.client.GetActiveObject(target_progid, dynamic=True)
        except (COMError, OSError):
            entries = _discover_photoshop_progids()
            if not explicit and target_progid == "Photoshop.Application":
                default_clsids = {
                    e["clsid"].lower()
                    for e in entries
                    if e["progid"].lower() == "photoshop.application" and e.get("clsid")
                }
                tried_clsids = set(default_clsids)
                for entry in entries:
                    pid = entry["progid"]
                    if pid.lower() == "photoshop.application":
                        continue
                    clsid_low = (entry.get("clsid") or "").lower()
                    if clsid_low and clsid_low in tried_clsids:
                        continue
                    if clsid_low:
                        tried_clsids.add(clsid_low)
                    try:
                        app = comtypes.client.GetActiveObject(pid, dynamic=True)
                        log(f"Kết nối Photoshop đang chạy qua {pid} (mặc định {target_progid} không hoạt động).")
                        return app
                    except (COMError, OSError):
                        continue
            log(f"Photoshop chưa chạy ({target_progid}), đang mở Photoshop...")
            try:
                return comtypes.client.CreateObject(target_progid, dynamic=True)
            except (COMError, OSError) as exc:
                raise RuntimeError(_format_connect_error(target_progid, exc, entries)) from exc

    def _get_app(self):
        if self._app is not None:
            try:
                _ = self._app.Name  # kiểm tra kết nối còn sống
                return self._app
            except Exception as e:  # noqa: BLE001
                if _hr(e) in BUSY:
                    return self._app
                log(f"Mất kết nối Photoshop ({e}); nối lại.")
                self._app = None
        self._app = self._connect()
        return self._app

    def _run_sync(self, code: str, busy_deadline: float | None = None,
                  abort: threading.Event | None = None) -> str:
        deadline = busy_deadline if busy_deadline is not None else (time.monotonic() + BUSY_RETRY_SECONDS)
        delay = 0.25
        while True:
            if abort is not None and abort.is_set():
                raise RuntimeError("Photoshop đang bận hoặc lệnh đã bị huỷ/quá hạn trước khi gửi.")
            # Connection/probe failures happen before dispatch and cannot replay JSX.
            app = self._get_app()
            if abort is not None and abort.is_set():
                raise RuntimeError("Photoshop đang bận hoặc lệnh đã bị huỷ/quá hạn trước khi gửi.")
            try:
                return app.DoJavaScript(code)
            except Exception as e:  # noqa: BLE001
                hr = _hr(e)
                now = time.monotonic()
                # RPC_E_CALL_REJECTED / RETRYLATER mean dispatch was rejected.
                if hr in BUSY and now < deadline and not (abort is not None and abort.is_set()):
                    sleep_for = min(delay, deadline - now)
                    if sleep_for > 0:
                        time.sleep(sleep_for)
                    if abort is not None and abort.is_set():
                        raise RuntimeError("Photoshop đang bận hoặc lệnh đã bị huỷ/quá hạn trước khi gửi.") from e
                    if time.monotonic() >= deadline:
                        raise RuntimeError("Photoshop đang bận (có hộp thoại đang mở hoặc đang sửa chữ?). Đóng hộp thoại rồi thử lại.") from e
                    delay = min(delay * 2, 2.0)
                    continue
                if hr in DISCONNECTED:
                    self._app = None  # reconnect only for a subsequent new request
                    raise OutcomeUnknownError(
                        "Mất kết nối sau khi gửi JSX; kết quả chưa xác định. "
                        "Không tự chạy lại lệnh; kiểm tra trạng thái Photoshop trước."
                    ) from e
                if hr in BUSY:
                    raise RuntimeError("Photoshop đang bận (có hộp thoại đang mở hoặc đang sửa chữ?). Đóng hộp thoại rồi thử lại.") from e
                raise

    async def run(self, code: str, timeout: float = TIMEOUT) -> str:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout phải là số giây hữu hạn lớn hơn 0")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        if self._unknown and self._pending is not None and not self._pending.done():
            raise OutcomeUnknownError(
                "Lệnh trước vẫn đang chạy, kết quả chưa xác định. "
                "Đợi Photoshop hoàn tất; không tự chạy lại lệnh."
            )
        if self._waiters + int(self._gate.locked()) >= self.MAX_WAITERS + 1:
            raise RuntimeError("Hàng đợi Photoshop đã đầy; lệnh chưa được gửi.")
        self._waiters += 1
        try:
            try:
                # Direct acquire preserves external cancellation on Python 3.11.
                async with asyncio.timeout_at(deadline):
                    await self._gate.acquire()
            except asyncio.TimeoutError as e:
                raise RuntimeError("Hết thời gian chờ Photoshop; lệnh chưa được gửi.") from e
        finally:
            self._waiters -= 1
        try:
            # Deliver cancellation queued at lock handoff before submitting JSX.
            # Keep this checkpoint inside the release guard so it cannot leak the gate.
            await asyncio.sleep(0)
            # Recheck after admission: the preceding caller may have timed out.
            if self._pending is not None and not self._pending.done():
                raise OutcomeUnknownError(
                    "Lệnh trước vẫn đang chạy, kết quả chưa xác định. "
                    "Đợi Photoshop hoàn tất; không tự chạy lại lệnh."
                )
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise RuntimeError("Hết thời gian chờ Photoshop; lệnh chưa được gửi.")
            margin = 0.1 if remaining > 0.25 else min(remaining, max(0.04, remaining * 0.4))
            busy_deadline = time.monotonic() + min(BUSY_RETRY_SECONDS, max(0.0, remaining - margin))
            abort = threading.Event()
            self._unknown = False
            self._pending = self._pool.submit(self._run_sync, code, busy_deadline, abort)
            fut = asyncio.wrap_future(self._pending, loop=loop)
            # Retrieve late exceptions even when the original awaiter has left.
            fut.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            waiter: asyncio.Future[Any] = loop.create_future()

            def _forward(done: asyncio.Future[Any]) -> None:
                if waiter.done():
                    return
                if done.cancelled():
                    waiter.cancel()
                elif (exc := done.exception()) is not None:
                    waiter.set_exception(exc)
                else:
                    waiter.set_result(done.result())

            fut.add_done_callback(_forward)
            try:
                return await asyncio.wait_for(waiter, remaining)
            except asyncio.TimeoutError as e:
                abort.set()
                self._unknown = True
                raise OutcomeUnknownError(
                    f"Photoshop không trả lời sau {timeout:.0f}s; kết quả chưa xác định. "
                    "Lệnh có thể vẫn đang chạy. Không tự chạy lại; kiểm tra trạng thái khi hoàn tất."
                ) from e
            except asyncio.CancelledError:
                abort.set()
                self._unknown = True
                raise
        finally:
            self._gate.release()


INSTRUCTIONS = """\
Photoshop MCP — quy tắc làm việc (đọc trước khi thao tác). Trả lời chủ dự án bằng tiếng Việt.

LÀM NGAY: việc nhỏ (1-3 thao tác) làm luôn, không trình bày kế hoạch. Chưa rõ thì làm bước đầu rồi nhìn kết quả.
KIỂM TRA MỘT LẦN: chỉ ở cuối, 1 ảnh toàn cảnh + 1 crop 100% vùng quan trọng (mọi chỗ "xuất ảnh xem" bên dưới là chỗ này).
Chỉnh lại tối đa 2 lượt; chưa ổn thì dừng, báo chủ dự án cái còn sai.

CÁCH LÀM
1. Việc nhiều bước (chèn nhiều logo/chữ, dàn trang): viết MỘT script cho photoshop_execute_jsx làm hết,
   bọc trong activeDocument.suspendHistory("Tên bước", "...") để thành 1 bước Undo. Không gọi từng công cụ lẻ hàng chục lần.
2. Dàn bố cục ngoài Photoshop trước (vd Python/PIL vẽ lên ảnh nền xuất từ PSD), xem ổn rồi mới áp vào PSD một lần.
3. Trước khi báo xong: xuất ảnh (photoshop_export_image) và tự mở xem, xem cả ở 100% nếu cần độ nét.
4. Thêm nhiều layer -> luôn gom vào group lồng nhau theo cấu trúc nội dung, tên tiếng Việt rõ nghĩa
   (vd "Logo NTT" > "Hàng 1" > "Nhà tài trợ Vàng"). Không để layer rời rạc.
5. KHÔNG tự lưu đè file (save/Ctrl+S, close save=True) khi chủ dự án chưa đồng ý. Không xoá layer cũ: ẩn đi.

KHÔNG ĐỤNG NGƯỜI DÙNG
6. Người dùng có thể đang thao tác trong Photoshop cùng lúc. Lỗi "Photoshop đang bận" = họ đang dùng / có hộp thoại: báo họ, đừng thử dồn dập.
7. photoshop_undo / đổi activeHistoryState: chỉ khi bước cuối đúng là của bạn (kiểm tra tên bước trong historyStates);
   nếu người dùng đã thao tác sau đó thì sửa trực tiếp, đừng lùi History.
8. Ảnh xuất phụ thuộc layer đang ẩn/hiện do người dùng bật tắt; để kiểm tra vị trí thì đọc bounds layer, đừng so ảnh.

BẪY KỸ THUẬT
9. Chỉ định layer bằng id (file thường có nhiều layer trùng tên). Lấy id từ photoshop_get_active_document_info.
10. Toạ độ/kích thước của server này luôn là pixel. File 300 ppi: cỡ chữ pt = px * 72 / 300.
11. Logo/ảnh: chèn bằng photoshop_place_image (Smart Object nhúng từ file gốc), co một lần tới kích thước cuối,
    KHÔNG phóng to quá kích thước file gốc (mờ). Không lồng Smart Object rồi co thêm. Logo tối màu trên nền tối: làm bản sáng màu.
12. Sửa nội dung Smart Object (.psb mở trong Temp) phải lưu .psb thì file chính mới cập nhật.
13. ExtendScript: layer.move(group, ElementPlacement.PLACEATEND) lỗi "Illegal Argument" -> dùng ElementPlacement.INSIDE
    (đưa lên đầu group, nên duyệt ngược thứ tự). Group con tạo bằng group.layerSets.add().
14. Layer tô màu (Solid Color) / adjustment luôn có sẵn mask trắng; photoshop_layer_mask sẽ thay mask cũ.
15. Script lỗi giữa chừng trong suspendHistory vẫn có thể để lại thay đổi dở (vd group rỗng): kiểm tra và dọn lại.

GHÉP VẬT VÀO ẢNH (composite)
0. DÙNG photoshop_composite_object: 1 lần gọi dựng đủ group (bóng tiếp xúc, bóng tán xạ, bóng đổ, hạ sáng, ám màu, hạt nhiễu,
   blur), tự lấy mẫu màu nền, trả kèm ảnh xem trước. Quy trình chuẩn: get_active_document_info + 1 ảnh toàn cảnh
   (export max_size=1600) -> chọn vị trí/góc/hướng sáng -> composite_object -> xem ảnh trả về -> gọi lại chỉnh tham số
   tối đa 2 lượt (group cũ tự ẩn). Tổng ~4-6 lần gọi. Chỉ tự dựng layer bằng execute_jsx khi công cụ thiếu thứ cần.
   Các mục dưới là cách chọn tham số cho đúng.
16. Khớp phối cảnh + tỉ lệ thật của vật trước tiên. Biến dạng NGAY TRÊN Smart Object trong Photoshop (photoshop_distort_layer
    bóp 4 góc; photoshop_transform_layer để co/xoay); KHÔNG xuất vật ra Python/OpenCV bẻ rồi dán lại (mất Smart Object, không chỉnh lại được).
    Vật cứng không uốn theo nền gồ ghề: nó chỉ chạm nền ở vài điểm.
16b. Ảnh tỉ lệ 2:1 (vd 7776x3888) gần như chắc là ảnh 360° equirectangular: đường thẳng bị cong, mặt đất phía dưới bị kéo giãn.
    Không dùng công thức phối cảnh camera thường. Đặt vật ở dải đất ngay dưới đường chân trời (ít méo), nén dẹt theo chiều dọc
    tương ứng độ xa; vật càng xuống thấp càng phải kéo giãn ngang. Nói rõ với chủ dự án là đang xử lý ảnh 360°.
17. Bóng theo hình dạng vật, không theo khuôn: luôn có bóng tiếp xúc (đậm, sát, đứt đoạn ở chỗ vật không chạm nền)
    + bóng mờ xung quanh. Bóng đổ dài chỉ khi vật có độ cao (cắm nghiêng, kênh lên); vật mỏng nằm bệt thì gần như không có.
18. Khớp màu/sáng: Curves cho điểm đen-trắng, màu môi trường hắt lên vật. Kim loại bóng phản chiếu môi trường
    (nằm dưới đất thường tối, xám, ngả màu nền), giữ điểm sáng chói ở mép vát, đúng hướng sáng.
19. Khớp độ nét (blur nhẹ theo DOF) và HẠT NHIỄU (layer noise) — thiếu bước này nhìn vẫn như dán.
20. Thứ đè lên vật (cỏ, sỏi, hạt đất) script không mask đẹp được: nói rõ phần này cần chấm cọ tay hoặc Select Subject trên nền.
21. Có thể thử Harmonize của Photoshop trước, nhưng ảnh lớn phải hạ xuống ~3000px (tính năng AI hay treo với ảnh to).
22. Xong: xuất ảnh, tự xem cả toàn cảnh và crop 100% vùng tiếp xúc rồi mới báo.

MASK NGƯỜI/VẬT: tách nhiều chủ thể (để Generative Fill, chỉnh màu...) -> photoshop_subject_masks 1 lần gọi với danh sách khung,
   không tự viết Select Subject/crop/paste bằng execute_jsx. Xem ảnh trả về, báo chủ thể nào bị dính nhau để người dùng sửa.
   Đặt name ("Tượng 4") + desc ngắn ("Tù nhân áo nâu giơ tay") + z (lớn = đứng trước) cho mọi khung chồng nhau.
   Mask gồm cả đồ cầm tay; không gồm bóng dưới đất và người thật đi ngang. Có `stuck_together` -> báo người dùng cặp nào cần sửa tay.

BIẾN TƯỢNG THÀNH NGƯỜI THẬT (cách chủ dự án đã duyệt)
- KHÔNG dùng Generative Fill (xoá sạch pixel, mất form áo; script cũng không gọi được nó). KHÔNG "chỉnh tay" bằng
  Dust&Scratches/Add Noise lên tượng (làm nát bề mặt). Chỉnh màu/texture chỉ đổi màu, không hết chất tượng.
- Làm: gửi NGUYÊN NGƯỜI kèm nền xung quanh cho Copilot gen (tool gen hàng loạt: C:/Users/trong/.gemini/tools/copilot-imagegen/README.md).
  1) Ẩn các group mask màu, photoshop_export_image region quanh tượng cắt ĐÚNG tỉ lệ 2:3 (dọc) -> Copilot trả 1024x1536 / 1365x2048
     nên đặt lại chỉ cần scale. Lưu JPG (<10MB) vào thư mục gen/ của dự án.
  2) File task: mỗi phương án 1 task riêng (`--variants` của gen-parallel đang lỗi), attach = ảnh crop. Prompt: biến tượng thành
     người thật, GIỮ NGUYÊN dáng, tỉ lệ, vị trí, khung hình, nền; vải cotton MỜ không bóng, không nếp điêu khắc; da có lỗ chân lông,
     không bóng sáp. Chạy 3-4 phương án, ghép thành 1 ảnh so sánh xem 1 lần, chọn bản tốt nhất. Ảnh ra giống hệt ảnh gửi = tool tải nhầm
     ảnh đính kèm (đã sửa 2026-11-16), so pixel để phát hiện.
     Vải/da còn bóng như tượng -> lượt 2: gửi chính ảnh người thật vừa gen, prompt NGẮN chỉ xin vải cotton mờ + da tự nhiên.
  3) photoshop_place_image vào đúng góc trên-trái của vùng crop, width = chiều rộng crop. Group riêng "Tượng N người thật (Copilot)".
  4) Mask: lấy từ layer "Mask tượng N (sửa mask ở đây)" CHỦ DỰ ÁN ĐÃ SỬA TAY (đọc lại trong PSD, không dùng mask tự tính cũ),
     nới ~30px + feather ~10px để không lộ viền tượng cũ (siết sát mép -> lộ bóng ma tượng quanh đầu/ngón tay).
  5) Xuất ảnh xem toàn cảnh + crop 100% đầu/tay/chân. Không xoá bản cũ, chỉ ẩn. Không lưu file khi chưa được đồng ý.
- Chỉ cần đổi trang phục: vẫn gửi nguyên người (để Copilot giữ đúng dáng), rồi chỉ lấy phần áo bằng mask quần áo chủ dự án sửa tay.
- MẪU CODE CHUẨN (chép dùng, đừng tự mò). Toàn bộ 1 lượt ghép = 1 lần gọi photoshop_execute_jsx:
    function sid(s){return stringIDToTypeID(s)}
    function selLayer(id){var r=new ActionReference();r.putIdentifier(sid("layer"),id);var d=new ActionDescriptor();
      d.putReference(sid("null"),r);executeAction(sid("select"),d,DialogModes.NO);}
    // nạp mask của layer id thành vùng chọn; add=true để cộng dồn nhiều tượng
    function loadMask(id,add){selLayer(id);var sel=new ActionReference();sel.putProperty(sid("channel"),sid("selection"));
      var m=new ActionReference();m.putEnumerated(sid("channel"),sid("channel"),sid("mask"));var d=new ActionDescriptor();
      if(add){d.putReference(sid("null"),m);d.putReference(sid("to"),sel);executeAction(sid("add"),d,DialogModes.NO);}
      else{d.putReference(sid("null"),sel);d.putReference(sid("to"),m);executeAction(sid("set"),d,DialogModes.NO);}}
    // đặt ảnh: placeEvent, rồi resize theo % để khớp đúng w x h vùng crop, rồi translate về góc trên-trái crop
    // tạo mask từ vùng chọn: make channel mask, using userMaskEnabled = revealSelection
  Crop gửi Copilot: doc.duplicate("tmp",true) -> crop([l,t,r,b]) -> saveAs PNG/JPG -> close không lưu. 1 script cho mọi vùng.
- BẪY ĐẶT ẢNH CÓ NỀN TRONG SUỐT: Smart Object đặt vào có bounds = phần CÓ PIXEL, không phải cả khung PNG.
  Muốn đặt đúng chỗ phải tính bbox alpha (python numpy nonzero) rồi translate tới (gốc crop + bbox.x, gốc crop + bbox.y).
- NHIỀU TƯỢNG NHỎ ĐỨNG GẦN NHAU: gộp chung 1 vùng crop 2:3, 1 task, mask = cộng dồn mask tay của tất cả tượng trong vùng.
- BỐI CẢNH LỊCH SỬ: trước khi viết prompt, hỏi/tra bối cảnh (nơi, năm). Ảnh này: Nhà lao Thiếu nhi Đà Lạt 1971-1973.
  Prompt ghi rõ năm + nơi + kiểu đồ thời đó; tù: quần áo cũ, ố, nhăn, vá, bụi bẩn (KHÔNG sạch đẹp). Nhìn kỹ tượng gốc mặc gì
  rồi tả đúng (vd áo sơ mi tối bỏ ngoài quần, KHÔNG phải vest) và viết "NOT a suit" khi model hay đoán sai.
  Chủ dự án đã duyệt cụm nào thì giữ nguyên, chỉ gen lại phần bị chê.
- MÁU / BẠO LỰC: Copilot chặn. Cách đã chạy được:
  1) Tẩy máu khỏi ảnh crop trước khi gửi (python cv2: mask pixel đỏ hue<20|>160, sat>60 trong vùng máu, dilate, cv2.inpaint).
  2) Prompt trung tính: không dùng các chữ blood, prisoner, torture, beat, fight, prison.
  3) Gen RIÊNG một ảnh "vải xám có vết rượu vang đỏ chảy dọc" (wine stains dripping) -> tách vết = ảnh / medianBlur(ảnh,81),
     alpha = (1 - kênh G) có ngưỡng; median 5-7 để bỏ hạt vải; co/đặt lên chỗ cần (đũng, đùi, chỗ tay nắm), chỉ hiện trên vải
     sáng (nhân alpha với mask độ sáng) + polygon giới hạn để không lem nền/người khác. Đặt layer Multiply. Ít quá thì tăng alpha.
  4) Layer máu tách từ tượng gốc thường KHÔNG khớp người mới (tư thế lệch) -> đừng dùng, làm theo bước 3.
- TOOL GEN COPILOT: chạy gen-parallel ở chế độ nền, KHÔNG ngồi chờ/hỏi tiến độ liên tục. Khi huỷ giữa chừng phải tắt hết tiến
  trình node gen-assets/gen-parallel (PowerShell: Get-CimInstance Win32_Process name=node.exe, lọc CommandLine, Stop-Process),
  nếu không lượt sau báo "Tài khoản N đang được một lượt gen khác dùng". Đổi file task trong gen.config.json ở GỐC dự án.
  Ghép xong nhiều ảnh: dán 3-4 bản cạnh nhau thành 1 ảnh so sánh (PIL) rồi xem 1 lần, không mở từng file.
- CHI TIẾT NHỎ (ánh bén lưỡi lam...): vẽ vệt sáng giả nhìn rất xấu, chủ dự án đã bỏ. Không tự vẽ highlight bằng tay; nếu cần thì
  gen bằng Copilot cả vùng nhỏ đó hoặc hỏi trước.

XEM ẢNH NHANH
23. File lớn (> 4000px): xem toàn cảnh bằng photoshop_export_image max_size=1600-2000; xem chi tiết 100% bằng region=[l,t,r,b]
    (không xuất cả ảnh rồi tự cắt). Không dùng photoshop_save_document để lấy ảnh xem trước.
24. Vật đã nằm trong PSD (Smart Object) thì làm việc trên layer đó; không quét ổ đĩa tìm file gốc.
25. Mô tả công cụ + hướng dẫn này là đủ; không đọc mã nguồn server. Lỗi quá giờ / outcome_unknown: lệnh có thể vẫn chạy.
    Không tự chạy lại lệnh sửa; đợi hoàn tất rồi đọc trạng thái Photoshop để xác định thay đổi đã xảy ra trước khi làm tiếp.
27. GỌI ÍT, NHANH: mỗi lần gọi công cụ tốn thời gian chủ dự án chờ. Trước khi gọi, viết sẵn cả chuỗi việc vào 1 script
    (đặt layer + mask + đổi blend + xuất ảnh kiểm tra trong CÙNG một execute_jsx). Không gọi get_active_document_info lặp lại
    (gọi 1 lần đầu, nhớ id). Không xuất cả ảnh 7776px để xem 1 góc: crop bằng duplicate+crop trong script. Không đọc lại file
    vừa ghi. Lệnh chạy lâu (gen Copilot) chạy nền, làm việc khác hoặc báo chủ dự án rồi chờ thông báo.
26. Gộp việc: thường 1 script xem trạng thái + 1-3 script dựng + 1-2 lần xuất ảnh kiểm tra. Quá ~10 lần gọi công cụ mà
    chưa có kết quả = đang đi sai, dừng lại báo chủ dự án hướng đang làm.
"""

ps = PS()
mcp = FastMCP("Photoshop", instructions=INSTRUCTIONS)


async def jsx(title: str, body: str, args: dict[str, Any] | None = None, history: bool = False,
              timeout: float = TIMEOUT) -> dict[str, Any]:
    """Chạy `body` (thân hàm JS nhận ARGS) trong Photoshop và trả về dict."""
    code = (
        LIB + "\n__mcpRun(" + json.dumps(title) + "," + json.dumps(args or {}) +
        ",function(ARGS){\n" + body + "\n}," + ("true" if history else "false") + ");"
    )
    try:
        raw = await ps.run(code, timeout)
    except OutcomeUnknownError as e:
        return {"success": False, "error": str(e), "outcome_unknown": True}
    except Exception as e:  # noqa: BLE001
        return {"success": False, "error": str(e)}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {"success": True, "result": raw}
    if data.get("success") and isinstance(data.get("result"), dict):
        return {"success": True, **data["result"]}
    if data.get("line") is None:
        data.pop("line", None)
    return data


def _output_file_snapshot(file_path: str) -> tuple[int, int] | None:
    """Capture size and high-resolution modification time before Photoshop writes."""
    if not isinstance(file_path, str) or not file_path.strip():
        return None
    try:
        stat = Path(file_path).stat()
        return (stat.st_size, stat.st_mtime_ns) if Path(file_path).is_file() else None
    except (OSError, ValueError):
        return None


def _verify_output_file(result: dict[str, Any], before: tuple[int, int] | None = None) -> dict[str, Any]:
    """Verify a successful Photoshop save/export produced a non-empty, fresh local file."""
    if not result.get("success"):
        return result
    file_path = result.get("file_path")
    if not isinstance(file_path, str) or not file_path.strip():
        return {"success": False, "error": "Photoshop reported success without an output file path."}
    try:
        output = Path(file_path)
        stat = output.stat()
        if not output.is_file() or stat.st_size <= 0:
            raise OSError("output is missing, not a regular file, or empty")
        if before is not None and (stat.st_size, stat.st_mtime_ns) == before:
            raise OSError("output file was not changed by this save/export")
    except (OSError, ValueError) as error:
        return {"success": False, "file_path": file_path,
                "error": f"Photoshop reported success but the output file could not be verified: {error}"}
    return {**result, "verified": True, "file_size_bytes": stat.st_size}


_KNOWN_OUTPUT_EXTS = {".psd", ".psb", ".jpg", ".jpeg", ".png", ".tif", ".tiff", ".webp", ".bmp", ".gif"}
_FMT_EXT_MAP = {"psd": ".psd", "jpg": ".jpg", "jpeg": ".jpg", "png": ".png", "webp": ".webp"}
_WIN_RESERVED_STEMS = frozenset({
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
})
_REGEX_PREV_KEYWORDS = {
    "return", "throw", "case", "in", "instanceof", "typeof", "void", "delete", "new", "else", "do",
}
_PAREN_STMT_KEYWORDS = {"if", "while", "for", "with"}


def _is_finite_num(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


def _is_int_value(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int)


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _check_safe_win_path_str(file_path: str, label: str = "file_path") -> None:
    if not isinstance(file_path, str) or not file_path.strip():
        raise ValueError(f"{label} is required")
    if _has_control_chars(file_path):
        raise ValueError(f"{label} contains control characters")
    slash_norm = file_path.lstrip().replace("/", "\\")
    if slash_norm.startswith("\\\\?\\") or slash_norm.startswith("\\\\.\\"):
        raise ValueError("Windows device paths (\\\\?\\ or \\\\.\\) are not supported")
    if slash_norm.startswith("\\\\"):
        raise ValueError("UNC network paths (\\\\...) are not supported")
    stripped = file_path.lstrip()
    rest = stripped[2:] if len(stripped) >= 2 and stripped[1] == ":" and stripped[0].isalpha() else stripped
    if ":" in rest:
        raise ValueError(f"{label} must not contain alternate data stream colons")
    for seg in re.split(r"[\\/]+", rest):
        if not seg or seg in (".", ".."):
            continue
        stem = seg.rstrip(" .").split(".", 1)[0].rstrip(" .").upper()
        if stem in _WIN_RESERVED_STEMS:
            raise ValueError(f"{label} uses a reserved Windows device name: {seg}")


def _validate_rgb(r: Any, g: Any, b: Any, label: str = "color") -> Optional[str]:
    for channel, val in (("r", r), ("g", g), ("b", b)):
        if not _is_finite_num(val) or not (0 <= val <= 255):
            return f"{label}.{channel} must be a finite number between 0 and 255"
    return None


def _prepare_output_path(file_path: str, fmt: str) -> Path:
    _check_safe_win_path_str(file_path, "file_path")
    if file_path.rstrip().endswith(("/", "\\")):
        raise ValueError(f"Output path must be a file path, not a directory: {file_path}")
    target_ext = _FMT_EXT_MAP.get(fmt)
    if not target_ext:
        raise ValueError(f"Unknown format: {fmt}")
    raw_p = Path(file_path).expanduser()
    if raw_p.is_symlink():
        raise ValueError(f"file_path must not be a symlink: {file_path}")
    p = raw_p.resolve(strict=False)
    if p.exists() and p.is_dir():
        raise ValueError(f"Output path is a directory: {p}")
    if p.suffix.lower() in _KNOWN_OUTPUT_EXTS:
        target = p.with_suffix(target_ext)
    else:
        target = Path(f"{p}{target_ext}")
    raw_target = raw_p.with_suffix(target_ext) if raw_p.suffix.lower() in _KNOWN_OUTPUT_EXTS else Path(f"{raw_p}{target_ext}")
    if raw_target.is_symlink() or target.is_symlink():
        raise ValueError(f"file_path must not be a symlink: {target}")
    if target.exists() and target.is_dir():
        raise ValueError(f"Output path is a directory: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def _validate_input_file_path(file_path: str, label: str = "file_path") -> Path:
    _check_safe_win_path_str(file_path, label)
    raw_p = Path(file_path).expanduser()
    if raw_p.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {file_path}")
    p = raw_p.resolve(strict=False)
    if p.is_symlink():
        raise ValueError(f"{label} must not be a symlink: {file_path}")
    if not p.exists():
        raise ValueError(f"File not found: {file_path}")
    if not p.is_file():
        raise ValueError(f"{label} must point to a regular file, not a directory: {file_path}")
    return p


_ADJUSTMENT_TYPES = (
    "curves",
    "levels",
    "hue_saturation",
    "color_balance",
    "brightness_contrast",
    "vibrance",
    "black_and_white",
    "exposure",
    "gradient_map",
    "photo_filter",
)
_ADJ_VALID_CHANNELS = {
    "composite", "master", "red", "green", "blue",
    "cyan", "magenta", "yellow", "black",
    "lightness", "a", "b", "gray",
}
_HUE_SAT_RANGES = {
    "reds": (1, 315, 345, 15, 45),
    "yellows": (2, 15, 45, 75, 105),
    "greens": (3, 75, 105, 135, 165),
    "cyans": (4, 135, 165, 195, 225),
    "blues": (5, 195, 225, 255, 285),
    "magentas": (6, 255, 285, 315, 345),
}
_PHOTO_FILTER_PRESETS = {
    "warming_85": [236, 138, 0],
    "warming_lba": [250, 150, 0],
    "warming_81": [235, 177, 19],
    "cooling_80": [0, 109, 255],
    "cooling_lbb": [0, 93, 255],
    "cooling_82": [0, 181, 255],
    "red": [234, 26, 26],
    "orange": [243, 132, 23],
    "yellow": [249, 227, 28],
    "green": [25, 201, 25],
    "cyan": [29, 203, 234],
    "blue": [29, 53, 234],
    "violet": [155, 29, 234],
    "magenta": [227, 24, 227],
    "sepia": [172, 122, 51],
    "deep_red": [255, 0, 0],
    "deep_blue": [0, 0, 255],
    "deep_emerald": [0, 141, 0],
    "deep_yellow": [255, 213, 0],
    "underwater": [0, 194, 177],
}


def _validate_rgb_seq(value: Any, label: str) -> list[float]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{label} must be a [r, g, b] list of 3 numbers")
    err = _validate_rgb(value[0], value[1], value[2], label)
    if err:
        raise ValueError(err)
    return [float(value[0]), float(value[1]), float(value[2])]


def _validate_curve_points(pts: Any, label: str) -> list[list[float]]:
    if not isinstance(pts, (list, tuple)) or not (2 <= len(pts) <= 16):
        raise ValueError(f"{label} must contain 2–16 [x, y] points")
    out: list[list[float]] = []
    prev_x: Optional[float] = None
    for idx, pt in enumerate(pts):
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError(f"{label}[{idx}] must be [x, y]")
        x, y = pt[0], pt[1]
        if not _is_finite_num(x) or not _is_finite_num(y):
            raise ValueError(f"{label}[{idx}] coordinates must be finite numbers")
        if not (0 <= x <= 255) or not (0 <= y <= 255):
            raise ValueError(f"{label}[{idx}] coordinates must be between 0 and 255")
        fx, fy = float(x), float(y)
        if prev_x is not None and fx <= prev_x:
            raise ValueError(f"{label} points must have strictly increasing x values")
        prev_x = fx
        out.append([fx, fy])
    return out


def _validate_levels_entry(data: dict[str, Any], channel: str, label: str) -> dict[str, Any]:
    allowed = {"input_black", "input_white", "gamma", "output_black", "output_white", "input", "output", "channel"}
    unknown = set(data.keys()) - allowed
    if unknown:
        raise ValueError(f"Unknown levels params in {label}: {', '.join(sorted(unknown))}")
    if "input" in data and ("input_black" in data or "input_white" in data):
        raise ValueError(f"{label}: specify either 'input' or 'input_black'/'input_white', not both")
    if "output" in data and ("output_black" in data or "output_white" in data):
        raise ValueError(f"{label}: specify either 'output' or 'output_black'/'output_white', not both")
    if "input" in data:
        inp = data["input"]
        if not isinstance(inp, (list, tuple)) or len(inp) != 2:
            raise ValueError(f"{label}.input must be [input_black, input_white]")
        in_b, in_w = inp[0], inp[1]
    else:
        in_b = data.get("input_black", 0)
        in_w = data.get("input_white", 255)
    if not _is_int_value(in_b) or not (0 <= in_b <= 254):
        raise ValueError(f"{label}.input_black must be an integer between 0 and 254")
    if not _is_int_value(in_w) or not (1 <= in_w <= 255):
        raise ValueError(f"{label}.input_white must be an integer between 1 and 255")
    if in_b >= in_w:
        raise ValueError(f"{label}: input_black must be < input_white")
    gamma = data.get("gamma", 1.0)
    if not _is_finite_num(gamma) or not (0.1 <= gamma <= 9.99):
        raise ValueError(f"{label}.gamma must be between 0.1 and 9.99")
    if "output" in data:
        outp = data["output"]
        if not isinstance(outp, (list, tuple)) or len(outp) != 2:
            raise ValueError(f"{label}.output must be [output_black, output_white]")
        out_b, out_w = outp[0], outp[1]
    else:
        out_b = data.get("output_black", 0)
        out_w = data.get("output_white", 255)
    if not _is_int_value(out_b) or not (0 <= out_b <= 255):
        raise ValueError(f"{label}.output_black must be an integer between 0 and 255")
    if not _is_int_value(out_w) or not (0 <= out_w <= 255):
        raise ValueError(f"{label}.output_white must be an integer between 0 and 255")
    return {
        "channel": channel,
        "input_black": int(in_b),
        "input_white": int(in_w),
        "gamma": float(gamma),
        "output_black": int(out_b),
        "output_white": int(out_w),
    }


def _validate_adjustment_params(adj_type: str, params: dict[str, Any]) -> dict[str, Any]:
    if adj_type == "curves":
        unknown = set(params.keys()) - {"points", "channels"}
        if unknown:
            raise ValueError(f"Unknown curves params: {', '.join(sorted(unknown))}")
        if "points" in params and "channels" in params:
            raise ValueError("Specify either 'points' or 'channels' for curves, not both")
        if "channels" in params:
            chans = params["channels"]
            if not isinstance(chans, dict) or not chans:
                raise ValueError("curves.channels must be a non-empty dict")
            entries = []
            for ch_name, pts in chans.items():
                if not isinstance(ch_name, str) or ch_name.strip().lower() not in _ADJ_VALID_CHANNELS:
                    raise ValueError(f"Unknown curves channel: {ch_name}")
                entries.append({
                    "channel": ch_name.strip().lower(),
                    "points": _validate_curve_points(pts, f"curves.channels.{ch_name}"),
                })
            return {"entries": entries}
        pts = params.get("points", [[0, 0], [255, 255]])
        return {"entries": [{"channel": "composite", "points": _validate_curve_points(pts, "curves.points")}]}

    if adj_type == "levels":
        if "channels" in params:
            if set(params.keys()) != {"channels"}:
                raise ValueError("Cannot combine 'channels' with top-level levels keys")
            chans = params["channels"]
            if not isinstance(chans, dict) or not chans:
                raise ValueError("levels.channels must be a non-empty dict")
            entries = []
            for ch_name, cfg in chans.items():
                if not isinstance(ch_name, str) or ch_name.strip().lower() not in _ADJ_VALID_CHANNELS:
                    raise ValueError(f"Unknown levels channel: {ch_name}")
                if not isinstance(cfg, dict) or "channel" in cfg:
                    raise ValueError(f"levels.channels.{ch_name} must be a dict of level bounds")
                entries.append(_validate_levels_entry(cfg, ch_name.strip().lower(), f"levels.channels.{ch_name}"))
            return {"entries": entries}
        ch = params.get("channel", "composite")
        if not isinstance(ch, str) or ch.strip().lower() not in _ADJ_VALID_CHANNELS:
            raise ValueError(f"Unknown levels channel: {ch}")
        return {"entries": [_validate_levels_entry(params, ch.strip().lower(), "levels")]}

    if adj_type == "hue_saturation":
        unknown = set(params.keys()) - {"colorize", "hue", "saturation", "lightness", "ranges"}
        if unknown:
            raise ValueError(f"Unknown hue_saturation params: {', '.join(sorted(unknown))}")
        colorize = params.get("colorize", False)
        if not isinstance(colorize, bool):
            raise ValueError("hue_saturation.colorize must be a boolean")
        hue = params.get("hue", 0)
        sat = params.get("saturation", 0)
        lgt = params.get("lightness", 0)
        if colorize:
            if not _is_int_value(hue) or not (0 <= hue <= 360):
                raise ValueError("hue_saturation.hue must be an integer between 0 and 360 when colorize=True")
            if not _is_int_value(sat) or not (0 <= sat <= 100):
                raise ValueError("hue_saturation.saturation must be an integer between 0 and 100 when colorize=True")
            if "ranges" in params and params["ranges"] is not None:
                raise ValueError("hue_saturation.ranges cannot be used when colorize=True")
        else:
            if not _is_int_value(hue) or not (-180 <= hue <= 180):
                raise ValueError("hue_saturation.hue must be an integer between -180 and 180")
            if not _is_int_value(sat) or not (-100 <= sat <= 100):
                raise ValueError("hue_saturation.saturation must be an integer between -100 and 100")
        if not _is_int_value(lgt) or not (-100 <= lgt <= 100):
            raise ValueError("hue_saturation.lightness must be an integer between -100 and 100")
        range_entries: list[dict[str, int]] = []
        if params.get("ranges") is not None:
            ranges = params["ranges"]
            if not isinstance(ranges, dict):
                raise ValueError("hue_saturation.ranges must be a dict")
            for r_name, r_cfg in ranges.items():
                r_norm = r_name.strip().lower() if isinstance(r_name, str) else ""
                if r_norm not in _HUE_SAT_RANGES:
                    raise ValueError(f"Unknown hue_saturation range: {r_name}")
                if not isinstance(r_cfg, dict):
                    raise ValueError(f"hue_saturation.ranges.{r_name} must be a dict")
                r_unknown = set(r_cfg.keys()) - {"hue", "saturation", "lightness"}
                if r_unknown:
                    raise ValueError(f"Unknown hue_saturation range params in {r_name}: {', '.join(sorted(r_unknown))}")
                rh = r_cfg.get("hue", 0)
                rs = r_cfg.get("saturation", 0)
                rl = r_cfg.get("lightness", 0)
                if not _is_int_value(rh) or not (-180 <= rh <= 180):
                    raise ValueError(f"ranges.{r_name}.hue must be an integer between -180 and 180")
                if not _is_int_value(rs) or not (-100 <= rs <= 100):
                    raise ValueError(f"ranges.{r_name}.saturation must be an integer between -100 and 100")
                if not _is_int_value(rl) or not (-100 <= rl <= 100):
                    raise ValueError(f"ranges.{r_name}.lightness must be an integer between -100 and 100")
                lcl, br, bs, es, er = _HUE_SAT_RANGES[r_norm]
                range_entries.append({
                    "local_range": lcl, "begin_ramp": br, "begin_sustain": bs,
                    "end_sustain": es, "end_ramp": er,
                    "hue": int(rh), "saturation": int(rs), "lightness": int(rl),
                })
        return {
            "colorize": colorize, "hue": int(hue), "saturation": int(sat),
            "lightness": int(lgt), "ranges": range_entries,
        }

    if adj_type == "color_balance":
        unknown = set(params.keys()) - {"shadows", "midtones", "highlights", "preserve_luminosity"}
        if unknown:
            raise ValueError(f"Unknown color_balance params: {', '.join(sorted(unknown))}")
        out: dict[str, Any] = {}
        for tone in ("shadows", "midtones", "highlights"):
            vec = params.get(tone, [0, 0, 0])
            if not isinstance(vec, (list, tuple)) or len(vec) != 3 or not all(_is_finite_num(v) and -100 <= v <= 100 for v in vec):
                raise ValueError(f"color_balance.{tone} must be 3 numbers between -100 and 100")
            out[tone] = [int(round(v)) for v in vec]
        pl = params.get("preserve_luminosity", True)
        if not isinstance(pl, bool):
            raise ValueError("color_balance.preserve_luminosity must be a boolean")
        out["preserve_luminosity"] = pl
        return out

    if adj_type == "brightness_contrast":
        unknown = set(params.keys()) - {"brightness", "contrast", "use_legacy"}
        if unknown:
            raise ValueError(f"Unknown brightness_contrast params: {', '.join(sorted(unknown))}")
        legacy = params.get("use_legacy", False)
        if not isinstance(legacy, bool):
            raise ValueError("brightness_contrast.use_legacy must be a boolean")
        br = params.get("brightness", 0)
        ct = params.get("contrast", 0)
        b_min, b_max = (-100, 100) if legacy else (-150, 150)
        c_min, c_max = (-100, 100) if legacy else (-50, 100)
        if not _is_int_value(br) or not (b_min <= br <= b_max):
            raise ValueError(f"brightness_contrast.brightness must be an integer between {b_min} and {b_max}")
        if not _is_int_value(ct) or not (c_min <= ct <= c_max):
            raise ValueError(f"brightness_contrast.contrast must be an integer between {c_min} and {c_max}")
        return {"brightness": int(br), "contrast": int(ct), "use_legacy": legacy}

    if adj_type == "vibrance":
        unknown = set(params.keys()) - {"vibrance", "saturation"}
        if unknown:
            raise ValueError(f"Unknown vibrance params: {', '.join(sorted(unknown))}")
        vib = params.get("vibrance", 0)
        sat = params.get("saturation", 0)
        if not _is_int_value(vib) or not (-100 <= vib <= 100):
            raise ValueError("vibrance.vibrance must be an integer between -100 and 100")
        if not _is_int_value(sat) or not (-100 <= sat <= 100):
            raise ValueError("vibrance.saturation must be an integer between -100 and 100")
        return {"vibrance": int(vib), "saturation": int(sat)}

    if adj_type == "black_and_white":
        defaults = {"red": 40, "yellow": 60, "green": 40, "cyan": 60, "blue": 20, "magenta": 80}
        unknown = set(params.keys()) - (set(defaults.keys()) | {"use_tint", "tint_color"})
        if unknown:
            raise ValueError(f"Unknown black_and_white params: {', '.join(sorted(unknown))}")
        out = {}
        for k, dval in defaults.items():
            v = params.get(k, dval)
            if not _is_int_value(v) or not (-200 <= v <= 300):
                raise ValueError(f"black_and_white.{k} must be an integer between -200 and 300")
            out[k] = int(v)
        has_tc = "tint_color" in params and params["tint_color"] is not None
        if "use_tint" in params:
            ut = params["use_tint"]
            if not isinstance(ut, bool):
                raise ValueError("black_and_white.use_tint must be a boolean")
            if not ut and has_tc:
                raise ValueError("black_and_white.tint_color cannot be set when use_tint=False")
        else:
            ut = has_tc
        out["use_tint"] = ut
        out["tint_color"] = _validate_rgb_seq(params["tint_color"], "black_and_white.tint_color") if has_tc else None
        return out

    if adj_type == "exposure":
        unknown = set(params.keys()) - {"exposure", "offset", "gamma", "gamma_correction"}
        if unknown:
            raise ValueError(f"Unknown exposure params: {', '.join(sorted(unknown))}")
        if "gamma" in params and "gamma_correction" in params:
            raise ValueError("Specify either 'gamma' or 'gamma_correction' for exposure, not both")
        exp = params.get("exposure", 0.0)
        off = params.get("offset", 0.0)
        gam = params.get("gamma", params.get("gamma_correction", 1.0))
        if not _is_finite_num(exp) or not (-20.0 <= exp <= 20.0):
            raise ValueError("exposure.exposure must be between -20.0 and 20.0")
        if not _is_finite_num(off) or not (-0.5 <= off <= 0.5):
            raise ValueError("exposure.offset must be between -0.5 and 0.5")
        if not _is_finite_num(gam) or not (0.01 <= gam <= 9.99):
            raise ValueError("exposure.gamma must be between 0.01 and 9.99")
        return {"exposure": float(exp), "offset": float(off), "gamma": float(gam)}

    if adj_type == "gradient_map":
        unknown = set(params.keys()) - {"stops", "dither", "reverse", "gradient_name"}
        if unknown:
            raise ValueError(f"Unknown gradient_map params: {', '.join(sorted(unknown))}")
        dither = params.get("dither", False)
        reverse = params.get("reverse", False)
        gname = params.get("gradient_name", "Custom")
        if not isinstance(dither, bool):
            raise ValueError("gradient_map.dither must be a boolean")
        if not isinstance(reverse, bool):
            raise ValueError("gradient_map.reverse must be a boolean")
        if not isinstance(gname, str) or not gname.strip() or _has_control_chars(gname):
            raise ValueError("gradient_map.gradient_name must be a non-empty string without control characters")
        raw_stops = params.get("stops")
        if raw_stops is None:
            stops = [
                {"color": [0.0, 0.0, 0.0], "location": 0.0, "midpoint": 50},
                {"color": [255.0, 255.0, 255.0], "location": 100.0, "midpoint": 50},
            ]
        else:
            if not isinstance(raw_stops, list) or not (2 <= len(raw_stops) <= 32):
                raise ValueError("gradient_map.stops must contain 2–32 stop dicts")
            stops = []
            for idx, st in enumerate(raw_stops):
                if not isinstance(st, dict):
                    raise ValueError(f"gradient_map.stops[{idx}] must be a dict")
                st_unknown = set(st.keys()) - {"color", "location", "midpoint"}
                if st_unknown:
                    raise ValueError(f"Unknown keys in gradient_map.stops[{idx}]: {', '.join(sorted(st_unknown))}")
                if "color" not in st or "location" not in st:
                    raise ValueError(f"gradient_map.stops[{idx}] requires 'color' and 'location'")
                loc = st["location"]
                if not _is_finite_num(loc) or not (0 <= loc <= 100):
                    raise ValueError(f"gradient_map.stops[{idx}].location must be between 0 and 100")
                mid = st.get("midpoint", 50)
                if not _is_int_value(mid) or not (5 <= mid <= 95):
                    raise ValueError(f"gradient_map.stops[{idx}].midpoint must be an integer between 5 and 95")
                stops.append({
                    "color": _validate_rgb_seq(st["color"], f"gradient_map.stops[{idx}].color"),
                    "location": float(loc),
                    "midpoint": int(mid),
                })
            stops.sort(key=lambda item: item["location"])
        return {"stops": stops, "dither": dither, "reverse": reverse, "gradient_name": gname}

    if adj_type == "photo_filter":
        unknown = set(params.keys()) - {"preset", "color", "density", "preserve_luminosity"}
        if unknown:
            raise ValueError(f"Unknown photo_filter params: {', '.join(sorted(unknown))}")
        has_preset = "preset" in params and params["preset"] is not None
        has_color = "color" in params and params["color"] is not None
        if has_preset and has_color:
            raise ValueError("Specify either 'preset' or 'color' for photo_filter, not both")
        if has_preset:
            p_raw = params["preset"]
            p_norm = p_raw.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(p_raw, str) else ""
            if p_norm not in _PHOTO_FILTER_PRESETS:
                raise ValueError(f"Unknown photo_filter preset: {p_raw}")
            color = [float(v) for v in _PHOTO_FILTER_PRESETS[p_norm]]
        elif has_color:
            color = _validate_rgb_seq(params["color"], "photo_filter.color")
        else:
            color = [float(v) for v in _PHOTO_FILTER_PRESETS["warming_85"]]
        density = params.get("density", 25)
        if not _is_int_value(density) or not (1 <= density <= 100):
            raise ValueError("photo_filter.density must be an integer between 1 and 100")
        pl = params.get("preserve_luminosity", True)
        if not isinstance(pl, bool):
            raise ValueError("photo_filter.preserve_luminosity must be a boolean")
        return {"color": color, "density": int(density), "preserve_luminosity": pl}

    raise ValueError(f"Unknown adjustment_type: {adj_type}")


def _validate_filter_params(filter_type: str, params: dict[str, Any]) -> dict[str, Any]:
    if filter_type == "gaussian_blur":
        unknown = set(params.keys()) - {"radius"}
        if unknown:
            raise ValueError(f"Unknown gaussian_blur params: {', '.join(sorted(unknown))}")
        radius = params.get("radius", 5.0)
        if not _is_finite_num(radius) or not (0.1 <= radius <= 1000.0):
            raise ValueError("gaussian_blur.radius must be between 0.1 and 1000.0")
        return {"radius": float(radius)}

    if filter_type == "motion_blur":
        unknown = set(params.keys()) - {"angle", "distance"}
        if unknown:
            raise ValueError(f"Unknown motion_blur params: {', '.join(sorted(unknown))}")
        angle = params.get("angle", 0)
        distance = params.get("distance", 10.0)
        if not _is_int_value(angle) or not (-360 <= angle <= 360):
            raise ValueError("motion_blur.angle must be an integer between -360 and 360")
        if not _is_finite_num(distance) or not (1.0 <= distance <= 2000.0):
            raise ValueError("motion_blur.distance must be between 1.0 and 2000.0")
        return {"angle": int(angle), "distance": float(distance)}

    if filter_type == "unsharp_mask":
        unknown = set(params.keys()) - {"amount", "radius", "threshold"}
        if unknown:
            raise ValueError(f"Unknown unsharp_mask params: {', '.join(sorted(unknown))}")
        amount = params.get("amount", 100.0)
        radius = params.get("radius", 1.0)
        threshold = params.get("threshold", 0)
        if not _is_finite_num(amount) or not (1.0 <= amount <= 500.0):
            raise ValueError("unsharp_mask.amount must be between 1.0 and 500.0")
        if not _is_finite_num(radius) or not (0.1 <= radius <= 250.0):
            raise ValueError("unsharp_mask.radius must be between 0.1 and 250.0")
        if not _is_int_value(threshold) or not (0 <= threshold <= 255):
            raise ValueError("unsharp_mask.threshold must be an integer between 0 and 255")
        return {"amount": float(amount), "radius": float(radius), "threshold": int(threshold)}

    if filter_type == "smart_sharpen":
        unknown = set(params.keys()) - {"amount", "radius", "noise_reduction", "remove", "angle"}
        if unknown:
            raise ValueError(f"Unknown smart_sharpen params: {', '.join(sorted(unknown))}")
        amount = params.get("amount", 100.0)
        radius = params.get("radius", 1.0)
        nr = params.get("noise_reduction", 0.0)
        rm_raw = params.get("remove", "lens_blur")
        rm = rm_raw.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(rm_raw, str) else ""
        angle = params.get("angle", 0)
        if not _is_finite_num(amount) or not (1.0 <= amount <= 500.0):
            raise ValueError("smart_sharpen.amount must be between 1.0 and 500.0")
        if not _is_finite_num(radius) or not (0.1 <= radius <= 64.0):
            raise ValueError("smart_sharpen.radius must be between 0.1 and 64.0")
        if not _is_finite_num(nr) or not (0.0 <= nr <= 100.0):
            raise ValueError("smart_sharpen.noise_reduction must be between 0.0 and 100.0")
        if rm not in ("gaussian_blur", "lens_blur", "motion_blur"):
            raise ValueError(f"Unknown smart_sharpen.remove: {rm_raw}")
        if not _is_int_value(angle) or not (-360 <= angle <= 360):
            raise ValueError("smart_sharpen.angle must be an integer between -360 and 360")
        return {"amount": float(amount), "radius": float(radius), "noise_reduction": float(nr), "remove": rm, "angle": int(angle)}

    if filter_type == "high_pass":
        unknown = set(params.keys()) - {"radius"}
        if unknown:
            raise ValueError(f"Unknown high_pass params: {', '.join(sorted(unknown))}")
        radius = params.get("radius", 10.0)
        if not _is_finite_num(radius) or not (0.1 <= radius <= 1000.0):
            raise ValueError("high_pass.radius must be between 0.1 and 1000.0")
        return {"radius": float(radius)}

    if filter_type == "add_noise":
        unknown = set(params.keys()) - {"amount", "distribution", "monochromatic"}
        if unknown:
            raise ValueError(f"Unknown add_noise params: {', '.join(sorted(unknown))}")
        amount = params.get("amount", 5.0)
        dist_raw = params.get("distribution", "gaussian")
        dist = dist_raw.strip().lower() if isinstance(dist_raw, str) else ""
        mono = params.get("monochromatic", True)
        if not _is_finite_num(amount) or not (0.1 <= amount <= 400.0):
            raise ValueError("add_noise.amount must be between 0.1 and 400.0")
        if dist not in ("gaussian", "uniform"):
            raise ValueError(f"Unknown add_noise.distribution: {dist_raw}")
        if not isinstance(mono, bool):
            raise ValueError("add_noise.monochromatic must be a boolean")
        return {"amount": float(amount), "distribution": dist, "monochromatic": mono}

    raise ValueError(f"Unknown filter_type: {filter_type}")


_BLEND_MODES_ALL = {
    "normal", "dissolve", "behind", "clear", "darken", "multiply", "colorburn", "linearburn",
    "darkercolor", "lighten", "screen", "colordodge", "lineardodge", "add", "lineardodgeadd",
    "lightercolor", "overlay", "softlight", "hardlight", "vividlight", "linearlight",
    "pinlight", "hardmix", "difference", "exclusion", "subtract", "divide", "hue",
    "saturation", "color", "colorblend", "luminosity",
}


def _normalize_blend_mode(name: Any, allow_fill_only: bool = False) -> str:
    if not isinstance(name, str) or not name.strip() or _has_control_chars(name):
        raise ValueError("blend_mode must be a non-empty string")
    key = re.sub(r"[^a-zA-Z]", "", name).lower()
    if key not in _BLEND_MODES_ALL:
        raise ValueError(f"Unknown blend_mode: {name}")
    if not allow_fill_only and key in ("behind", "clear"):
        raise ValueError(f"blend_mode '{name}' is only valid for fill operations")
    return key


def _resolve_output_quality(fmt: str, quality: Any, lossless: Any) -> int:
    if not isinstance(lossless, bool):
        raise ValueError("lossless must be a boolean")
    if fmt == "jpg":
        q = 10 if quality is None else quality
        if not _is_int_value(q) or not (0 <= q <= 12):
            raise ValueError("quality must be an integer between 0 and 12 for jpg")
        return int(q)
    if fmt == "webp":
        q = 80 if quality is None else quality
        if not _is_int_value(q) or not (0 <= q <= 100):
            raise ValueError("quality must be an integer between 0 and 100 for webp")
        return int(q)
    if quality is not None:
        if not _is_int_value(quality) or not (0 <= quality <= 100):
            raise ValueError("quality must be an integer between 0 and 100")
        return int(quality)
    return 10


def _validate_layer_style_params(style_type: str, params: dict[str, Any]) -> dict[str, Any]:
    if style_type == "clear_styles":
        if params:
            raise ValueError("clear_styles does not accept params")
        return {}

    if style_type == "drop_shadow":
        unknown = set(params.keys()) - {
            "color", "opacity", "angle", "distance", "spread", "size",
            "blend_mode", "use_global_light", "enabled",
        }
        if unknown:
            raise ValueError(f"Unknown drop_shadow params: {', '.join(sorted(unknown))}")
        color = _validate_rgb_seq(params.get("color", [0, 0, 0]), "drop_shadow.color")
        opacity = params.get("opacity", 75.0)
        angle = params.get("angle", 120.0)
        distance = params.get("distance", 5.0)
        spread = params.get("spread", 0.0)
        size = params.get("size", 5.0)
        bm = _normalize_blend_mode(params.get("blend_mode", "multiply"), allow_fill_only=False)
        ugl = params.get("use_global_light", True)
        enabled = params.get("enabled", True)
        if not _is_finite_num(opacity) or not (0 <= opacity <= 100):
            raise ValueError("drop_shadow.opacity must be between 0 and 100")
        if not _is_finite_num(angle) or not (-180 <= angle <= 180):
            raise ValueError("drop_shadow.angle must be between -180 and 180")
        if not _is_finite_num(distance) or not (0 <= distance <= 30000):
            raise ValueError("drop_shadow.distance must be between 0 and 30000")
        if not _is_finite_num(spread) or not (0 <= spread <= 100):
            raise ValueError("drop_shadow.spread must be between 0 and 100")
        if not _is_finite_num(size) or not (0 <= size <= 250):
            raise ValueError("drop_shadow.size must be between 0 and 250")
        if not isinstance(ugl, bool) or not isinstance(enabled, bool):
            raise ValueError("drop_shadow.use_global_light and enabled must be booleans")
        return {
            "color": color, "opacity": float(opacity), "angle": float(angle),
            "distance": float(distance), "spread": float(spread), "size": float(size),
            "blend_mode": bm, "use_global_light": ugl, "enabled": enabled,
        }

    if style_type == "stroke":
        unknown = set(params.keys()) - {"color", "size", "position", "opacity", "blend_mode", "enabled"}
        if unknown:
            raise ValueError(f"Unknown stroke params: {', '.join(sorted(unknown))}")
        color = _validate_rgb_seq(params.get("color", [0, 0, 0]), "stroke.color")
        size = params.get("size", 3.0)
        pos_raw = params.get("position", "outside")
        pos = pos_raw.strip().lower() if isinstance(pos_raw, str) else ""
        opacity = params.get("opacity", 100.0)
        bm = _normalize_blend_mode(params.get("blend_mode", "normal"), allow_fill_only=False)
        enabled = params.get("enabled", True)
        if not _is_finite_num(size) or not (1 <= size <= 250):
            raise ValueError("stroke.size must be between 1 and 250")
        if pos not in ("outside", "inside", "center"):
            raise ValueError(f"Unknown stroke.position: {pos_raw}")
        if not _is_finite_num(opacity) or not (0 <= opacity <= 100):
            raise ValueError("stroke.opacity must be between 0 and 100")
        if not isinstance(enabled, bool):
            raise ValueError("stroke.enabled must be a boolean")
        return {
            "color": color, "size": float(size), "position": pos,
            "opacity": float(opacity), "blend_mode": bm, "enabled": enabled,
        }

    if style_type == "outer_glow":
        unknown = set(params.keys()) - {"color", "opacity", "technique", "spread", "size", "blend_mode", "enabled"}
        if unknown:
            raise ValueError(f"Unknown outer_glow params: {', '.join(sorted(unknown))}")
        color = _validate_rgb_seq(params.get("color", [255, 255, 190]), "outer_glow.color")
        opacity = params.get("opacity", 75.0)
        tech_raw = params.get("technique", "softer")
        tech = tech_raw.strip().lower() if isinstance(tech_raw, str) else ""
        spread = params.get("spread", 0.0)
        size = params.get("size", 5.0)
        bm = _normalize_blend_mode(params.get("blend_mode", "screen"), allow_fill_only=False)
        enabled = params.get("enabled", True)
        if not _is_finite_num(opacity) or not (0 <= opacity <= 100):
            raise ValueError("outer_glow.opacity must be between 0 and 100")
        if tech not in ("softer", "precise"):
            raise ValueError(f"Unknown outer_glow.technique: {tech_raw}")
        if not _is_finite_num(spread) or not (0 <= spread <= 100):
            raise ValueError("outer_glow.spread must be between 0 and 100")
        if not _is_finite_num(size) or not (0 <= size <= 250):
            raise ValueError("outer_glow.size must be between 0 and 250")
        if not isinstance(enabled, bool):
            raise ValueError("outer_glow.enabled must be a boolean")
        return {
            "color": color, "opacity": float(opacity), "technique": tech,
            "spread": float(spread), "size": float(size), "blend_mode": bm, "enabled": enabled,
        }

    if style_type == "inner_glow":
        unknown = set(params.keys()) - {"color", "opacity", "technique", "source", "choke", "size", "blend_mode", "enabled"}
        if unknown:
            raise ValueError(f"Unknown inner_glow params: {', '.join(sorted(unknown))}")
        color = _validate_rgb_seq(params.get("color", [255, 255, 190]), "inner_glow.color")
        opacity = params.get("opacity", 75.0)
        tech_raw = params.get("technique", "softer")
        tech = tech_raw.strip().lower() if isinstance(tech_raw, str) else ""
        src_raw = params.get("source", "edge")
        src = src_raw.strip().lower() if isinstance(src_raw, str) else ""
        choke = params.get("choke", 0.0)
        size = params.get("size", 5.0)
        bm = _normalize_blend_mode(params.get("blend_mode", "screen"), allow_fill_only=False)
        enabled = params.get("enabled", True)
        if not _is_finite_num(opacity) or not (0 <= opacity <= 100):
            raise ValueError("inner_glow.opacity must be between 0 and 100")
        if tech not in ("softer", "precise"):
            raise ValueError(f"Unknown inner_glow.technique: {tech_raw}")
        if src not in ("edge", "center"):
            raise ValueError(f"Unknown inner_glow.source: {src_raw}")
        if not _is_finite_num(choke) or not (0 <= choke <= 100):
            raise ValueError("inner_glow.choke must be between 0 and 100")
        if not _is_finite_num(size) or not (0 <= size <= 250):
            raise ValueError("inner_glow.size must be between 0 and 250")
        if not isinstance(enabled, bool):
            raise ValueError("inner_glow.enabled must be a boolean")
        return {
            "color": color, "opacity": float(opacity), "technique": tech, "source": src,
            "choke": float(choke), "size": float(size), "blend_mode": bm, "enabled": enabled,
        }

    if style_type == "color_overlay":
        unknown = set(params.keys()) - {"color", "opacity", "blend_mode", "enabled"}
        if unknown:
            raise ValueError(f"Unknown color_overlay params: {', '.join(sorted(unknown))}")
        color = _validate_rgb_seq(params.get("color", [255, 0, 0]), "color_overlay.color")
        opacity = params.get("opacity", 100.0)
        bm = _normalize_blend_mode(params.get("blend_mode", "normal"), allow_fill_only=False)
        enabled = params.get("enabled", True)
        if not _is_finite_num(opacity) or not (0 <= opacity <= 100):
            raise ValueError("color_overlay.opacity must be between 0 and 100")
        if not isinstance(enabled, bool):
            raise ValueError("color_overlay.enabled must be a boolean")
        return {"color": color, "opacity": float(opacity), "blend_mode": bm, "enabled": enabled}

    if style_type == "gradient_overlay":
        unknown = set(params.keys()) - {
            "stops", "style", "angle", "scale", "opacity",
            "reverse", "dither", "align_with_layer", "blend_mode", "enabled",
        }
        if unknown:
            raise ValueError(f"Unknown gradient_overlay params: {', '.join(sorted(unknown))}")
        raw_stops = params.get("stops")
        if raw_stops is None:
            stops = [
                {"color": [0.0, 0.0, 0.0], "location": 0.0, "midpoint": 50},
                {"color": [255.0, 255.0, 255.0], "location": 100.0, "midpoint": 50},
            ]
        else:
            if not isinstance(raw_stops, list) or not (2 <= len(raw_stops) <= 32):
                raise ValueError("gradient_overlay.stops must contain 2–32 stop dicts")
            stops = []
            for idx, st in enumerate(raw_stops):
                if not isinstance(st, dict):
                    raise ValueError(f"gradient_overlay.stops[{idx}] must be a dict")
                st_unknown = set(st.keys()) - {"color", "location", "midpoint"}
                if st_unknown:
                    raise ValueError(f"Unknown keys in gradient_overlay.stops[{idx}]: {', '.join(sorted(st_unknown))}")
                if "color" not in st or "location" not in st:
                    raise ValueError(f"gradient_overlay.stops[{idx}] requires 'color' and 'location'")
                loc = st["location"]
                if not _is_finite_num(loc) or not (0 <= loc <= 100):
                    raise ValueError(f"gradient_overlay.stops[{idx}].location must be between 0 and 100")
                mid = st.get("midpoint", 50)
                if not _is_int_value(mid) or not (5 <= mid <= 95):
                    raise ValueError(f"gradient_overlay.stops[{idx}].midpoint must be an integer between 5 and 95")
                stops.append({
                    "color": _validate_rgb_seq(st["color"], f"gradient_overlay.stops[{idx}].color"),
                    "location": float(loc),
                    "midpoint": int(mid),
                })
            stops.sort(key=lambda item: item["location"])
        gstyle_raw = params.get("style", "linear")
        gstyle = gstyle_raw.strip().lower() if isinstance(gstyle_raw, str) else ""
        if gstyle not in ("linear", "radial", "angle", "reflected", "diamond"):
            raise ValueError(f"Unknown gradient_overlay.style: {gstyle_raw}")
        angle = params.get("angle", 90.0)
        scale = params.get("scale", 100.0)
        opacity = params.get("opacity", 100.0)
        reverse = params.get("reverse", False)
        dither = params.get("dither", False)
        align_with_layer = params.get("align_with_layer", True)
        bm = _normalize_blend_mode(params.get("blend_mode", "normal"), allow_fill_only=False)
        enabled = params.get("enabled", True)
        if not _is_finite_num(angle) or not (-180 <= angle <= 180):
            raise ValueError("gradient_overlay.angle must be between -180 and 180")
        if not _is_finite_num(scale) or not (10 <= scale <= 150):
            raise ValueError("gradient_overlay.scale must be between 10 and 150")
        if not _is_finite_num(opacity) or not (0 <= opacity <= 100):
            raise ValueError("gradient_overlay.opacity must be between 0 and 100")
        if not all(isinstance(v, bool) for v in (reverse, dither, align_with_layer, enabled)):
            raise ValueError("gradient_overlay boolean flags must be booleans")
        return {
            "stops": stops, "style": gstyle, "angle": float(angle), "scale": float(scale),
            "opacity": float(opacity), "reverse": reverse, "dither": dither,
            "align_with_layer": align_with_layer, "blend_mode": bm, "enabled": enabled,
        }

    raise ValueError(f"Unknown style_type: {style_type}")


def _has_top_level_return(script: str) -> bool:
    """Return True if `script` contains a top-level `return` statement outside comments/strings/regexes/functions."""
    n = len(script)
    i = 0
    brace_depth = 0
    func_brace_depths: list[int] = []
    paren_stack: list[bool] = []
    pending_func = False
    pending_paren_stmt = False
    can_regex = True
    prev_non_ws_dot = False

    def peek_non_ws_colon(pos: int) -> bool:
        j = pos
        while j < n:
            ch = script[j]
            if ch in " \t\r\n":
                j += 1
                continue
            if ch == "/" and j + 1 < n:
                if script[j + 1] == "/":
                    nl = script.find("\n", j + 2)
                    j = n if nl == -1 else nl + 1
                    continue
                if script[j + 1] == "*":
                    end = script.find("*/", j + 2)
                    if end == -1:
                        return False
                    j = end + 2
                    continue
            return ch == ":"
        return False

    while i < n:
        ch = script[i]
        if ch in " \t\r\n":
            i += 1
            continue
        if ch == "/" and i + 1 < n and script[i + 1] == "/":
            nl = script.find("\n", i + 2)
            i = n if nl == -1 else nl + 1
            continue
        if ch == "/" and i + 1 < n and script[i + 1] == "*":
            end = script.find("*/", i + 2)
            if end == -1:
                return False
            i = end + 2
            continue
        if ch in ("'", '"'):
            quote = ch
            i += 1
            while i < n:
                if script[i] == "\\":
                    i += 2
                    continue
                if script[i] == quote:
                    i += 1
                    break
                i += 1
            can_regex = False
            prev_non_ws_dot = False
            pending_paren_stmt = False
            continue
        if ch == "/" and can_regex:
            i += 1
            in_class = False
            while i < n:
                rc = script[i]
                if rc == "\\":
                    i += 2
                    continue
                if rc == "[":
                    in_class = True
                elif rc == "]" and in_class:
                    in_class = False
                elif rc == "/" and not in_class:
                    i += 1
                    break
                elif rc in "\r\n":
                    break
                i += 1
            while i < n and (script[i].isalnum() or script[i] == "_"):
                i += 1
            can_regex = False
            prev_non_ws_dot = False
            pending_paren_stmt = False
            continue
        if ch.isalpha() or ch in ("_", "$"):
            start = i
            i += 1
            while i < n and (script[i].isalnum() or script[i] in ("_", "$")):
                i += 1
            ident = script[start:i]
            is_prop_key = peek_non_ws_colon(i)
            if not prev_non_ws_dot:
                if ident == "return" and not func_brace_depths and not is_prop_key:
                    return True
                if ident == "function" and not pending_func and not is_prop_key:
                    pending_func = True
            pending_paren_stmt = (ident in _PAREN_STMT_KEYWORDS) and not prev_non_ws_dot and not is_prop_key
            can_regex = ident in _REGEX_PREV_KEYWORDS and not prev_non_ws_dot
            prev_non_ws_dot = False
            continue
        if ch.isdigit():
            i += 1
            while i < n and (script[i].isalnum() or script[i] in (".", "_")):
                i += 1
            can_regex = False
            prev_non_ws_dot = False
            pending_paren_stmt = False
            continue
        if ch == "{":
            if pending_func:
                func_brace_depths.append(brace_depth)
                pending_func = False
            brace_depth += 1
            can_regex = True
            prev_non_ws_dot = False
            pending_paren_stmt = False
            i += 1
            continue
        if ch == "}":
            if brace_depth > 0:
                brace_depth -= 1
            if func_brace_depths and brace_depth == func_brace_depths[-1]:
                func_brace_depths.pop()
            can_regex = True
            prev_non_ws_dot = False
            pending_paren_stmt = False
            i += 1
            continue
        if ch == "(":
            paren_stack.append(pending_paren_stmt)
            pending_paren_stmt = False
            can_regex = True
            prev_non_ws_dot = False
            i += 1
            continue
        if ch == ")":
            can_regex = paren_stack.pop() if paren_stack else False
            prev_non_ws_dot = False
            pending_paren_stmt = False
            i += 1
            continue
        if ch == "]":
            can_regex = False
            prev_non_ws_dot = False
            pending_paren_stmt = False
            i += 1
            continue
        if ch == ".":
            prev_non_ws_dot = True
            can_regex = False
            pending_paren_stmt = False
            i += 1
            continue
        if ch in ("+", "-") and i + 1 < n and script[i + 1] == ch:
            can_regex = False
            prev_non_ws_dot = False
            pending_paren_stmt = False
            i += 2
            continue
        can_regex = True
        prev_non_ws_dot = False
        pending_paren_stmt = False
        i += 1
    return False


# ---------------------------------------------------------------- thông tin

@mcp.tool()
async def photoshop_get_session_info() -> dict:
    """Thông tin phiên Photoshop: phiên bản, các file đang mở, file đang chọn. Kích thước tính bằng pixel."""
    if os.environ.get("PS_UXP_ENABLED") == "1":
        from uxp_tools import call
        return await call("get_session_info", {})
    return await jsx("info", r"""
var docs = [];
for (var i = 0; i < app.documents.length; i++) docs.push(__docInfo(app.documents[i]));
var a = app.documents.length ? __docInfo(app.activeDocument) : null;
return { is_running: true, version: app.version, build: (function(){try{return app.build;}catch(e){return null;}})(),
  ruler_units: __enum($.global.__mcpRU, "Units."), has_active_document: !!a, documents: docs, active_document: a };
""")


@mcp.tool()
async def photoshop_get_active_document_info(include_layers: bool = True, max_depth: _NumInt = -1) -> dict:
    """Thông tin file đang mở: kích thước (px), độ phân giải, hệ màu, cây layer (id, tên, đường dẫn Group/Layer,
    loại, hiện/ẩn, opacity, blend, khung bao px, có mask không, chữ của layer text).

    Args:
        include_layers: có trả cây layer không.
        max_depth: độ sâu tối đa trong group (-1 = không giới hạn, 0 = chỉ cấp trên cùng).
    """
    if os.environ.get("PS_UXP_ENABLED") == "1":
        from uxp_tools import call
        return await call("get_active_document_info", {"include_layers": include_layers, "max_depth": max_depth})
    return await jsx("doc", r"""
var d = __doc(), o = __docInfo(d);
o.active_layer = __brief(d.activeLayer);
if (ARGS.include_layers) o.layers = __layerTree(d, ARGS.max_depth);
return o;
""", {"include_layers": include_layers, "max_depth": max_depth})


@mcp.tool()
async def photoshop_get_selection_info() -> dict:
    """Vùng chọn hiện tại (khung bao bằng pixel), nếu có."""
    if os.environ.get("PS_UXP_ENABLED") == "1":
        from uxp_tools import call
        return await call("get_selection_info", {})
    return await jsx("sel", r"""
var d = __doc(), b = null;
try {
  b = d.selection.bounds;
} catch (e) {
  var _docName = null;
  try { _docName = d.name; } catch (_) {}
  if (!_docName || !app.documents.length) throw e;
  var msg = String(e && e.message ? e.message : e);
  var num = (e && typeof e.number === "number") ? e.number : null;
  if (/modal|busy|cancel|bận/i.test(msg) || num === 9 || num === 8007) throw e;
  if (num === 8800 || /no selection|no pixels|no such element|selection.*not.*available|not currently available|empty/i.test(msg)) {
    return { has_selection: false };
  }
  throw e;
}
return {
  has_selection: true,
  bounds: {
    left: __px(b[0]), top: __px(b[1]), right: __px(b[2]), bottom: __px(b[3]),
    width: __px(b[2]) - __px(b[0]), height: __px(b[3]) - __px(b[1])
  }
};
""")


# ---------------------------------------------------------------- file

@mcp.tool()
async def photoshop_create_document(width: _NumInt = 1000, height: _NumInt = 1000, name: str = "Untitled",
                                    mode: str = "rgb", resolution: _NumFloat = 72,
                                    fill: Literal["white", "transparent", "background"] = "white") -> dict:
    """Tạo file mới. width/height bằng pixel; mode: rgb | cmyk | grayscale | lab."""
    if not _is_int_value(width) or not (1 <= width <= 300000):
        return {"success": False, "error": "width must be an integer between 1 and 300000 px"}
    if not _is_int_value(height) or not (1 <= height <= 300000):
        return {"success": False, "error": "height must be an integer between 1 and 300000 px"}
    if not _is_finite_num(resolution) or not (0 < resolution <= 24000):
        return {"success": False, "error": "resolution must be a finite number > 0 and <= 24000"}
    if not isinstance(name, str) or not name.strip() or len(name) > 255 or _has_control_chars(name):
        return {"success": False, "error": "name must be 1–255 characters without control characters"}
    mode_norm = mode.strip().lower() if isinstance(mode, str) else ""
    if mode_norm not in ("rgb", "cmyk", "grayscale", "lab"):
        return {"success": False, "error": f"Unknown mode: {mode}"}
    fill_norm = fill.strip().lower() if isinstance(fill, str) else ""
    if fill_norm not in ("white", "transparent", "background"):
        return {"success": False, "error": f"Unknown fill: {fill}"}
    return await jsx("new", r"""
var modes = { rgb: NewDocumentMode.RGB, cmyk: NewDocumentMode.CMYK, grayscale: NewDocumentMode.GRAYSCALE, lab: NewDocumentMode.LAB };
var fills = { white: DocumentFill.WHITE, transparent: DocumentFill.TRANSPARENT, background: DocumentFill.BACKGROUNDCOLOR };
var m = modes[String(ARGS.mode).toLowerCase()]; if (!m) throw new Error("Unknown mode: " + ARGS.mode);
var fl = fills[String(ARGS.fill).toLowerCase()]; if (!fl) throw new Error("Unknown fill: " + ARGS.fill);
var d = app.documents.add(UnitValue(ARGS.width, "px"), UnitValue(ARGS.height, "px"), ARGS.resolution, ARGS.name, m, fl);
return { document: __docInfo(d) };
""", {"width": width, "height": height, "name": name, "mode": mode_norm, "resolution": resolution, "fill": fill_norm})


@mcp.tool()
async def photoshop_open_document(file_path: str) -> dict:
    """Mở file (PSD, PNG, JPG...). Nếu file đã mở thì chỉ chuyển sang file đó."""
    try:
        clean_path = str(_validate_input_file_path(file_path, "file_path"))
    except (OSError, ValueError) as error:
        return {"success": False, "error": str(error)}
    return await jsx("open", r"""
var f = new File(ARGS.file_path); if (!f.exists) throw new Error("File not found: " + ARGS.file_path);
for (var i = 0; i < app.documents.length; i++) { try { if (app.documents[i].fullName.fsName.toLowerCase() == f.fsName.toLowerCase()) { app.activeDocument = app.documents[i]; return { document: __docInfo(app.documents[i]), already_open: true }; } } catch (e) {} }
var d = app.open(f); return { document: __docInfo(d) };
""", {"file_path": clean_path})


@mcp.tool()
async def photoshop_save_document(file_path: str = "", format: Literal["psd", "jpg", "png", "webp"] = "psd",
                                  quality: Optional[_NumInt] = None, lossless: bool = False) -> dict:
    """Lưu file đang mở. file_path rỗng + psd = lưu đè (Ctrl+S).
    psd: Save As (file đang mở chuyển sang đường dẫn mới). jpg/png/webp: lưu một bản sao, file đang mở giữ nguyên.
    quality: JPG 0-12 (mặc định 10), WebP 0-100 (mặc định 80). lossless: nén không mất dữ liệu cho WebP.
    Muốn xuất ảnh thu nhỏ / cắt viền trong suốt thì dùng photoshop_export_image."""
    fmt = format.strip().lower() if isinstance(format, str) else ""
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in ("psd", "jpg", "png", "webp"):
        return {"success": False, "error": f"Unknown format: {format}"}
    try:
        eff_quality = _resolve_output_quality(fmt, quality, lossless)
    except ValueError as error:
        return {"success": False, "error": str(error)}
    if not isinstance(file_path, str) or _has_control_chars(file_path):
        return {"success": False, "error": "file_path must be a string without control characters"}
    if not file_path.strip():
        if fmt != "psd":
            return {"success": False, "error": f"file_path is required for {fmt}"}
        norm_path = ""
        output_before = None
    else:
        try:
            norm_path = str(_prepare_output_path(file_path, fmt))
        except (OSError, ValueError) as error:
            return {"success": False, "error": str(error)}
        output_before = _output_file_snapshot(norm_path)
    return _verify_output_file(await jsx("save", r"""
var d = __doc(), fmt = String(ARGS.format).toLowerCase();
if (!ARGS.file_path) {
  if (fmt != "psd") throw new Error("file_path is required for " + fmt);
  var hasFullName = false;
  try { hasFullName = !!d.fullName; } catch (e) {}
  if (!hasFullName) throw new Error("Document has never been saved; specify file_path to save.");
  d.save();
  return { file_path: d.fullName.fsName, format: "psd" };
}
var f = new File(ARGS.file_path), o;
if (fmt == "psd") {
  o = new PhotoshopSaveOptions(); o.layers = true; o.embedColorProfile = true;
  d.saveAs(f, o, false, Extension.LOWERCASE);
} else if (fmt == "jpg" || fmt == "jpeg" || fmt == "png" || fmt == "webp") {
  var c = d.duplicate("mcp_save_tmp", true);
  app.activeDocument = c;
  try {
    if (c.mode == DocumentMode.BITMAP) c.changeMode(ChangeMode.GRAYSCALE);
    if (c.mode != DocumentMode.RGB && c.mode != DocumentMode.GRAYSCALE) c.changeMode(ChangeMode.RGB);
    if (fmt == "webp") {
      if (c.mode != DocumentMode.RGB) c.changeMode(ChangeMode.RGB);
      if (c.bitsPerChannel != BitsPerChannelType.EIGHT) c.bitsPerChannel = BitsPerChannelType.EIGHT;
      __saveWebP(f, ARGS.quality, ARGS.lossless);
    } else {
      if (fmt == "png") {
        if (c.bitsPerChannel != BitsPerChannelType.EIGHT) c.bitsPerChannel = BitsPerChannelType.EIGHT;
        o = new PNGSaveOptions();
      } else {
        var prevBg = null;
        try {
          prevBg = app.backgroundColor;
          app.backgroundColor = __rgb(255, 255, 255);
          c.flatten();
        } finally {
          try { if (prevBg !== null) app.backgroundColor = prevBg; } catch (_) {}
        }
        if (c.bitsPerChannel != BitsPerChannelType.EIGHT) c.bitsPerChannel = BitsPerChannelType.EIGHT;
        o = new JPEGSaveOptions(); o.quality = ARGS.quality; o.embedColorProfile = true;
        fmt = "jpg";
      }
      c.saveAs(f, o, true, Extension.LOWERCASE);
    }
  } finally {
    try { c.close(SaveOptions.DONOTSAVECHANGES); } finally { try { app.activeDocument = d; } catch (_) {} }
  }
} else {
  throw new Error("Unknown format: " + fmt);
}
return { file_path: f.fsName, format: fmt };
""", {"file_path": norm_path, "format": fmt, "quality": eff_quality, "lossless": lossless}), output_before)


@mcp.tool()
async def photoshop_360_shadow_lift_preview(file_paths: list[str], output_dir: str,
                                            lift_opacity: _NumInt = 50,
                                            max_size: _NumInt = 2000,
                                            curve_layer_name: str = "Curves - Toi dien anh low-key") -> dict:
    """Create safe 360 shadow-lift JPEG previews without saving source PSDs.

    Opens each PSD read-only, lowers only the existing moody Curves adjustment opacity
    on a temporary editable copy, exports a JPEG and closes both documents without saving.
    Refuses an open Photoshop session and never overwrites previews. lift_opacity is the
    target Curves opacity (25–75%); max_size: 0 for full size, otherwise 640–4000 px.
    curve_layer_name must match exactly one visible Curves adjustment in a 2:1 PSD.
    """
    if not isinstance(file_paths, list) or not file_paths or len(file_paths) > 64:
        return {"success": False, "error": "file_paths must contain 1–64 PSD paths."}
    if type(lift_opacity) is not int or not 25 <= lift_opacity <= 75:
        return {"success": False, "error": "lift_opacity must be an integer from 25 to 75."}
    if type(max_size) is not int or (max_size != 0 and not 640 <= max_size <= 4000):
        return {"success": False, "error": "max_size must be 0 or an integer from 640 to 4000."}
    if not isinstance(curve_layer_name, str) or not curve_layer_name.strip():
        return {"success": False, "error": "curve_layer_name is required."}
    if not isinstance(output_dir, str) or not output_dir.strip():
        return {"success": False, "error": "output_dir is required."}
    try:
        for raw_src in file_paths:
            _check_safe_win_path_str(raw_src, "file_paths")
            if Path(raw_src).expanduser().is_symlink():
                raise ValueError(f"file_paths entry must not be a symlink: {raw_src}")
        _check_safe_win_path_str(output_dir, "output_dir")
        raw_dest = Path(output_dir).expanduser()
        if raw_dest.is_symlink():
            raise ValueError(f"output_dir must not be a symlink: {output_dir}")
        sources = [Path(value).expanduser().resolve(strict=True) for value in file_paths]
        destination = raw_dest.resolve()
        if destination.exists() and not destination.is_dir():
            raise ValueError(f"output_dir must be a directory: {destination}")
    except (OSError, TypeError, ValueError) as error:
        return {"success": False, "error": f"Invalid source or destination path: {error}"}
    if any(not source.is_file() or source.suffix.lower() != ".psd" for source in sources):
        return {"success": False, "error": "Every input must be an existing PSD file."}
    if len({str(source).casefold() for source in sources}) != len(sources):
        return {"success": False, "error": "Duplicate PSD paths are not allowed."}
    outputs = [(source, destination / f"{source.stem}_shadow_lift_preview.jpg") for source in sources]
    if len({str(target).casefold() for _, target in outputs}) != len(outputs):
        return {"success": False, "error": "Input PSD names collide in the output folder."}
    existing = [str(target) for _, target in outputs if target.exists()]
    if existing:
        return {"success": False, "error": "Refusing to overwrite existing preview output(s).", "existing_outputs": existing}
    try:
        destination.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return {"success": False, "error": f"Cannot prepare preview folder: {error}"}

    results = []
    for source, target in outputs:
        result = await jsx("Create safe 360 shadow-lift preview", r"""
if (app.documents.length != 0) throw new Error("Đóng các tài liệu đang mở trước khi tạo preview 360 để không làm gián đoạn phiên làm việc.");
var srcFile = new File(ARGS.source), outFile = new File(ARGS.output);
if (!srcFile.exists) throw new Error("Không tìm thấy PSD nguồn.");
if (outFile.exists) throw new Error("Từ chối ghi đè file preview đã tồn tại.");
var src = null, preview = null, result = null;
try {
  src = app.open(srcFile);
  preview = src.duplicate("mcp_360_shadow_preview", false);
  app.activeDocument = preview;
  if (__px(preview.width) !== 2 * __px(preview.height)) throw new Error("Cần ảnh equirectangular tỷ lệ 2:1.");
  var matches = [];
  function collectCurves(layers) {
    for (var i = 0; i < layers.length; i++) {
      var layer = layers[i];
      if (!layer.visible) continue;
      if (layer.typename === "LayerSet") collectCurves(layer.layers);
      else if (layer.name === ARGS.curve_layer_name && layer.kind === LayerKind.CURVES) matches.push(layer);
    }
  }
  collectCurves(preview.layers);
  if (matches.length !== 1) throw new Error("Cần đúng một layer Curves đang hiện, khớp tên đã chọn.");
  var curve = matches[0], originalOpacity = curve.opacity;
  if (ARGS.lift_opacity >= originalOpacity) throw new Error("Opacity đích phải thấp hơn opacity hiện tại.");
  curve.opacity = ARGS.lift_opacity;
  preview.flatten();
  if (preview.mode !== DocumentMode.RGB) preview.changeMode(ChangeMode.RGB);
  if (preview.bitsPerChannel !== BitsPerChannelType.EIGHT) preview.bitsPerChannel = BitsPerChannelType.EIGHT;

  if (ARGS.max_size > 0 && Math.max(__px(preview.width), __px(preview.height)) > ARGS.max_size) {
    var scale = ARGS.max_size / Math.max(__px(preview.width), __px(preview.height));
    preview.resizeImage(UnitValue(Math.round(__px(preview.width)*scale), "px"), UnitValue(Math.round(__px(preview.height)*scale), "px"), null, ResampleMethod.BICUBIC);
  }
  var options = new JPEGSaveOptions(); options.quality = 10; options.embedColorProfile = true;
  preview.saveAs(outFile, options, true, Extension.LOWERCASE);
  result = {file_path: outFile.fsName, format: "jpg", width: __px(preview.width), height: __px(preview.height),
    source_document: src.name, curve_layer_name: ARGS.curve_layer_name,
    original_opacity: originalOpacity, lift_opacity: ARGS.lift_opacity};
} finally {
  try { if (preview) preview.close(SaveOptions.DONOTSAVECHANGES); }
  finally { if (src) src.close(SaveOptions.DONOTSAVECHANGES); }
}
return result;
""", {"source": str(source), "output": str(target), "lift_opacity": lift_opacity,
       "curve_layer_name": curve_layer_name, "max_size": max_size}, timeout=max(TIMEOUT, 300))
        if not result.get("success"):
            results.append({"source": str(source), "output": str(target), **result})
            return {"success": False, "lift_opacity": lift_opacity,
                    "processed": len(results), "total": len(outputs), "results": results,
                    "error": "Preview batch stopped at the first Photoshop error; inspect session and outputs before retrying."}
        verified = _verify_output_file(result)
        results.append({"source": str(source), **verified})
        if not verified.get("success"):
            return {"success": False, "lift_opacity": lift_opacity,
                    "processed": len(results), "total": len(outputs), "results": results,
                    "error": "Preview batch stopped because an output file could not be verified."}
    return {"success": True, "lift_opacity": lift_opacity,
            "max_size": max_size, "processed": len(results), "total": len(outputs), "results": results}


@mcp.tool()
async def photoshop_export_image(file_path: str, format: Literal["jpg", "png", "webp"] = "jpg",
                                 quality: Optional[_NumInt] = None, max_size: _NumInt = 0,
                                 trim_transparent: bool = False, region: list[_NumInt] | None = None,
                                 lossless: bool = False) -> dict:
    """Xuất ảnh ghép các layer đang hiện ra; mặc định JPEG, file PSD không bị đổi.
    Thành công chỉ khi file đầu ra tồn tại, không rỗng và được xác minh; trả thêm verified và file_size_bytes.
    quality: JPG 0-12 (mặc định 10), WebP 0-100 (mặc định 80). lossless: nén không mất dữ liệu cho WebP.
    max_size: thu cạnh dài nhất về số pixel này (0 = giữ nguyên). Xem trước file lớn: dùng 1600-2000.
    region: [trái, trên, phải, dưới] px trên file gốc = chỉ xuất vùng đó (xem chi tiết 100% mà không xuất cả ảnh).
    trim_transparent: cắt viền trong suốt (PNG / WebP)."""
    fmt = format.strip().lower() if isinstance(format, str) else ""
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in ("jpg", "png", "webp"):
        return {"success": False, "error": f"Unknown format: {format} (expected jpg, png, or webp)"}
    try:
        eff_quality = _resolve_output_quality(fmt, quality, lossless)
    except ValueError as error:
        return {"success": False, "error": str(error)}
    if not _is_int_value(max_size) or max_size < 0:
        return {"success": False, "error": "max_size must be an integer >= 0"}
    if not isinstance(trim_transparent, bool):
        return {"success": False, "error": "trim_transparent must be a boolean"}
    if region is not None:
        if not isinstance(region, (list, tuple)) or len(region) != 4:
            return {"success": False, "error": "region phải là [trái, trên, phải, dưới]"}
        if not all(_is_finite_num(v) for v in region) or region[2] <= region[0] or region[3] <= region[1]:
            return {"success": False, "error": "region phải gồm 4 số hữu hạn với phải > trái và dưới > trên"}
    try:
        norm_path = str(_prepare_output_path(file_path, fmt))
    except (OSError, ValueError) as error:
        return {"success": False, "error": str(error)}
    output_before = _output_file_snapshot(norm_path)
    return _verify_output_file(await jsx("export", r"""
var src = __doc(), fmt = String(ARGS.format).toLowerCase();
// Nhân bản dạng đã gộp sẵn (mergeLayersOnly=true): nhanh hơn nhiều so với nhân bản đủ layer rồi mới gộp.
var d = src.duplicate("mcp_export_tmp", true);
app.activeDocument = d;  // PS 28: bản sao không tự lên trước -> crop báo "not frontmost"
try {
  if (ARGS.region) {
    var r = ARGS.region, W = __px(d.width), H = __px(d.height);
    r = [Math.max(0, r[0]), Math.max(0, r[1]), Math.min(W, r[2]), Math.min(H, r[3])];
    if (r[2] <= r[0] || r[3] <= r[1]) throw new Error("region is outside document bounds (" + W + "x" + H + ")");
    d.crop([UnitValue(r[0], "px"), UnitValue(r[1], "px"), UnitValue(r[2], "px"), UnitValue(r[3], "px")]);
  }
  var w = __px(d.width), h = __px(d.height), m = ARGS.max_size;
  if (m > 0 && Math.max(w, h) > m) {
    var s = m / Math.max(w, h);
    d.resizeImage(UnitValue(Math.max(1, Math.round(w * s)), "px"), UnitValue(Math.max(1, Math.round(h * s)), "px"), null, ResampleMethod.BICUBIC);
  }
  if (d.mode == DocumentMode.BITMAP) d.changeMode(ChangeMode.GRAYSCALE);
  if (d.mode != DocumentMode.RGB && d.mode != DocumentMode.GRAYSCALE) d.changeMode(ChangeMode.RGB);
  var f = new File(ARGS.file_path), o;
  if (fmt == "webp") {
    if (d.mode != DocumentMode.RGB) d.changeMode(ChangeMode.RGB);
    if (d.bitsPerChannel != BitsPerChannelType.EIGHT) d.bitsPerChannel = BitsPerChannelType.EIGHT;
    if (ARGS.trim) d.trim(TrimType.TRANSPARENT);
    if (__px(d.width) <= 0 || __px(d.height) <= 0) throw new Error("Document is empty after trimming transparent pixels");
    __saveWebP(f, ARGS.quality, ARGS.lossless);
  } else if (fmt == "png") {
    if (d.bitsPerChannel != BitsPerChannelType.EIGHT) d.bitsPerChannel = BitsPerChannelType.EIGHT;
    if (ARGS.trim) d.trim(TrimType.TRANSPARENT);
    if (__px(d.width) <= 0 || __px(d.height) <= 0) throw new Error("Document is empty after trimming transparent pixels");
    o = new PNGSaveOptions();
    d.saveAs(f, o, true, Extension.LOWERCASE);
  } else {
    var prevBg = null;
    try {
      prevBg = app.backgroundColor;
      app.backgroundColor = __rgb(255, 255, 255);
      d.flatten();
    } finally {
      try { if (prevBg !== null) app.backgroundColor = prevBg; } catch (_) {}
    }
    if (d.bitsPerChannel != BitsPerChannelType.EIGHT) d.bitsPerChannel = BitsPerChannelType.EIGHT;
    o = new JPEGSaveOptions(); o.quality = ARGS.quality; o.embedColorProfile = true;
    d.saveAs(f, o, true, Extension.LOWERCASE);
  }
  var out = { file_path: f.fsName, format: fmt, width: __px(d.width), height: __px(d.height) };
} finally { d.close(SaveOptions.DONOTSAVECHANGES); app.activeDocument = src; }
return out;
""", {"file_path": norm_path, "format": fmt, "quality": eff_quality, "max_size": max_size,
      "trim": trim_transparent, "region": list(region) if region is not None else None,
      "lossless": lossless}, timeout=max(TIMEOUT, 300)), output_before)


@mcp.tool()
async def photoshop_activate_document(name: str) -> dict:
    """Chuyển sang file đang mở có tên `name` (vd "Poster.psd")."""
    if not isinstance(name, str) or not name.strip() or _has_control_chars(name):
        return {"success": False, "error": "name is required"}
    return await jsx("activate", r"""
for (var i = 0; i < app.documents.length; i++) if (app.documents[i].name == ARGS.name) { app.activeDocument = app.documents[i]; return { document: __docInfo(app.documents[i]) }; }
throw new Error("Document not open: " + ARGS.name);
""", {"name": name})


@mcp.tool()
async def photoshop_close_document(save: bool = False) -> dict:
    """Đóng file đang mở. save=False bỏ thay đổi chưa lưu; save=True lưu đè trước khi đóng."""
    if not isinstance(save, bool):
        return {"success": False, "error": "save must be a boolean"}
    return await jsx("close", r"""
var d = __doc(), n = d.name;
if (ARGS.save) {
  var hasFullName = false;
  try { hasFullName = !!d.fullName; } catch (e) {}
  if (!hasFullName) throw new Error("Document '" + n + "' has never been saved; save with file_path first or close with save=false.");
}
d.close(ARGS.save ? SaveOptions.SAVECHANGES : SaveOptions.DONOTSAVECHANGES);
return { closed: n, saved: !!ARGS.save };
""", {"save": save})


# ---------------------------------------------------------------- tạo layer

@mcp.tool()
async def photoshop_create_text_layer(text: str, x: _NumInt = 100, y: _NumInt = 100, size: _NumInt = 24,
                                      color_r: _NumInt = 0, color_g: _NumInt = 0, color_b: _NumInt = 0,
                                      font: str = "", name: str = "") -> dict:
    """Tạo layer chữ. x, y: điểm đặt chữ (đường chân chữ dòng đầu), pixel. size: cỡ chữ bằng pixel.
    font: tên PostScript (vd "Arial-BoldMT"); rỗng = font hiện tại."""
    if not isinstance(text, str):
        return {"success": False, "error": "text must be a string"}
    if not _is_finite_num(x) or not _is_finite_num(y):
        return {"success": False, "error": "x and y must be finite numbers"}
    if not _is_finite_num(size) or size <= 0:
        return {"success": False, "error": "size must be a finite number > 0"}
    rgb_err = _validate_rgb(color_r, color_g, color_b)
    if rgb_err:
        return {"success": False, "error": rgb_err}
    if not isinstance(font, str) or _has_control_chars(font):
        return {"success": False, "error": "font must be a string without control characters"}
    if not isinstance(name, str) or _has_control_chars(name):
        return {"success": False, "error": "name must be a string without control characters"}
    return await jsx("Thêm chữ", r"""
var d = __doc(), l = d.artLayers.add(); l.kind = LayerKind.TEXT;
var t = l.textItem; t.contents = ARGS.text; t.size = UnitValue(ARGS.size * 72 / d.resolution, "pt");
t.color = __rgb(ARGS.r, ARGS.g, ARGS.b); if (ARGS.font) t.font = ARGS.font;
t.position = [UnitValue(ARGS.x, "px"), UnitValue(ARGS.y, "px")];
if (ARGS.name) l.name = ARGS.name;
return { layer: __brief(l) };
""", {"text": text, "x": x, "y": y, "size": size, "r": color_r, "g": color_g, "b": color_b, "font": font,
      "name": name}, history=True)


@mcp.tool()
async def photoshop_create_solid_color_layer(color_r: _NumInt = 255, color_g: _NumInt = 0, color_b: _NumInt = 0,
                                             name: str = "Color Fill") -> dict:
    """Tạo layer tô màu (Solid Color fill layer) phủ toàn file."""
    rgb_err = _validate_rgb(color_r, color_g, color_b)
    if rgb_err:
        return {"success": False, "error": rgb_err}
    if not isinstance(name, str) or not name.strip() or _has_control_chars(name):
        return {"success": False, "error": "name must be a non-empty string without control characters"}
    return await jsx("Thêm layer màu", r"""
var d = __doc();
var desc = new ActionDescriptor(), ref = new ActionReference(); ref.putClass(sTID("contentLayer")); desc.putReference(cTID("null"), ref);
var ld = new ActionDescriptor(); ld.putString(cTID("Nm  "), ARGS.name);
var sc = new ActionDescriptor(), c = new ActionDescriptor();
c.putDouble(cTID("Rd  "), ARGS.r); c.putDouble(cTID("Grn "), ARGS.g); c.putDouble(cTID("Bl  "), ARGS.b);
sc.putObject(cTID("Clr "), cTID("RGBC"), c); ld.putObject(cTID("Type"), sTID("solidColorLayer"), sc);
desc.putObject(cTID("Usng"), sTID("contentLayer"), ld); executeAction(cTID("Mk  "), desc, DialogModes.NO);
return { layer: __brief(d.activeLayer) };
""", {"r": color_r, "g": color_g, "b": color_b, "name": name}, history=True)


@mcp.tool()
async def photoshop_place_image(file_path: str, name: str = "", x: Optional[_NumInt] = None, y: Optional[_NumInt] = None,
                                width: Optional[_NumInt] = None, height: Optional[_NumInt] = None) -> dict:
    """Chèn ảnh từ file thành Smart Object nhúng. x, y: góc trên-trái (px). width/height: kích thước mới (px);
    chỉ cho một trong hai thì giữ tỉ lệ. Không cho gì thì giữ kích thước/vị trí Photoshop tự đặt."""
    if not isinstance(name, str) or _has_control_chars(name):
        return {"success": False, "error": "name must be a string without control characters"}
    for param, val in (("x", x), ("y", y)):
        if val is not None and not _is_finite_num(val):
            return {"success": False, "error": f"{param} must be a finite number"}
    for param, val in (("width", width), ("height", height)):
        if val is not None and (not _is_finite_num(val) or val <= 0):
            return {"success": False, "error": f"{param} must be a finite number > 0"}
    try:
        clean_path = str(_validate_input_file_path(file_path, "file_path"))
    except (OSError, ValueError) as error:
        return {"success": False, "error": str(error)}
    return await jsx("Chèn ảnh", r"""
var d = __doc(), f = new File(ARGS.file_path); if (!f.exists) throw new Error("File not found: " + ARGS.file_path);
var desc = new ActionDescriptor(); desc.putPath(cTID("null"), f);
desc.putEnumerated(cTID("FTcs"), cTID("QCSt"), cTID("Qcsa"));
executeAction(cTID("Plc "), desc, DialogModes.NO);
var l = d.activeLayer; if (ARGS.name) l.name = ARGS.name;
__transform(l, ARGS);
return { layer: __brief(l) };
""", {"file_path": clean_path, "name": name, "x": x, "y": y, "width": width, "height": height}, history=True)


@mcp.tool()
async def photoshop_create_group(name: str = "Group", layers: list[str] | None = None) -> dict:
    """Tạo group mới (đặt trên layer đang chọn); `layers` (id/tên/đường dẫn) sẽ được chuyển vào group."""
    if not isinstance(name, str) or not name.strip() or _has_control_chars(name):
        return {"success": False, "error": "name must be a non-empty string without control characters"}
    if layers is not None:
        if not isinstance(layers, list) or any(not isinstance(item, str) or not item.strip() for item in layers):
            return {"success": False, "error": "layers must be a list of non-empty layer references"}
    return await jsx("Tạo group", r"""
var d = __doc(), list = [], seenIds = {}, i;
for (i = 0; i < ARGS.layers.length; i++) {
  var item = __find(d, ARGS.layers[i]);
  if (item.isBackgroundLayer) throw new Error("Cannot place Background layer inside a group: " + item.name);
  if (seenIds[item.id]) throw new Error("Duplicate layer in group list: " + item.name);
  seenIds[item.id] = true;
  list.push(item);
}
for (i = 0; i < list.length; i++) {
  var cur = list[i].parent;
  while (cur && cur != d) {
    if (seenIds[cur.id]) throw new Error("Cannot group both parent and descendant layer: " + list[i].name);
    cur = cur.parent;
  }
}
var g = d.layerSets.add(); g.name = ARGS.name;
if (list.length) { g.move(list[0], ElementPlacement.PLACEBEFORE); for (i = list.length - 1; i >= 0; i--) list[i].move(g, ElementPlacement.INSIDE); }
return { group: __brief(g) };
""", {"name": name, "layers": layers or []}, history=True)


# ---------------------------------------------------------------- sửa layer

@mcp.tool()
async def photoshop_update_layer(layer: str = "", name: Optional[str] = None, visible: Optional[bool] = None,
                                 opacity: Optional[_NumFloat] = None, fill_opacity: Optional[_NumFloat] = None,
                                 blend_mode: Optional[str] = None, clipped: Optional[bool] = None,
                                 text: Optional[str] = None, select: bool = False) -> dict:
    """Sửa thuộc tính layer. layer: id, tên, hoặc đường dẫn "Group/Layer"; rỗng = layer đang chọn.
    blend_mode: normal, multiply, screen, overlay, softlight, hardlight, colordodge, lineardodge, darken, lighten,
    color, luminosity, hue, saturation, difference... clipped: bật/tắt clipping mask.
    text: đổi nội dung layer chữ. select=True: chọn layer này làm layer đang chọn."""
    if not isinstance(layer, str):
        return {"success": False, "error": "layer must be a string"}
    if name is not None:
        if not isinstance(name, str) or name == "" or _has_control_chars(name):
            return {"success": False, "error": "name cannot be empty or contain control characters"}
    if visible is not None and not isinstance(visible, bool):
        return {"success": False, "error": "visible must be a boolean"}
    if clipped is not None and not isinstance(clipped, bool):
        return {"success": False, "error": "clipped must be a boolean"}
    if not isinstance(select, bool):
        return {"success": False, "error": "select must be a boolean"}
    if opacity is not None and (not _is_finite_num(opacity) or not (0 <= opacity <= 100)):
        return {"success": False, "error": "opacity must be a finite number between 0 and 100"}
    if fill_opacity is not None and (not _is_finite_num(fill_opacity) or not (0 <= fill_opacity <= 100)):
        return {"success": False, "error": "fill_opacity must be a finite number between 0 and 100"}
    if blend_mode is not None and (not isinstance(blend_mode, str) or not blend_mode.strip()):
        return {"success": False, "error": "blend_mode cannot be empty"}
    if text is not None and not isinstance(text, str):
        return {"success": False, "error": "text must be a string"}
    return await jsx("Sửa layer", r"""
var d = __doc(), l = __find(d, ARGS.layer);
if (__has(ARGS.name)) l.name = ARGS.name;
if (l.isBackgroundLayer && (ARGS.visible === false || ARGS.opacity !== null || ARGS.fill_opacity !== null || __has(ARGS.blend_mode) || ARGS.clipped !== null)) {
  throw new Error("Cannot modify visibility/opacity/fill_opacity/blend_mode/clipped on Background layer (rename or unlock it first)");
}
if (ARGS.visible !== null) l.visible = ARGS.visible;
if (ARGS.opacity !== null) l.opacity = ARGS.opacity;
if (ARGS.fill_opacity !== null) {
  if (l.typename == "LayerSet") throw new Error("Cannot set fill_opacity on a group (LayerSet)");
  l.fillOpacity = ARGS.fill_opacity;
}
if (__has(ARGS.blend_mode)) {
  var key = String(ARGS.blend_mode).toUpperCase().replace(/[ _-]/g, "");
  var bmAlias = { COLOR: "COLORBLEND", ADD: "LINEARDODGE", LINEARDODGEADD: "LINEARDODGE" };
  if (bmAlias[key]) key = bmAlias[key];
  var bm = BlendMode[key];
  if (!bm) throw new Error("Unknown blend mode: " + ARGS.blend_mode);
  if (bm == BlendMode.PASSTHROUGH && l.typename != "LayerSet") {
    throw new Error("blend_mode 'pass_through' is only valid for groups (LayerSet)");
  }
  l.blendMode = bm;
}
if (ARGS.clipped !== null) {
  if (l.typename == "LayerSet") throw new Error("Cannot set clipped on a group (LayerSet)");
  l.grouped = ARGS.clipped;
}
if (ARGS.text !== null) {
  if (l.typename == "LayerSet" || l.kind != LayerKind.TEXT) throw new Error("Not a text layer");
  l.textItem.contents = ARGS.text;
}
if (ARGS.select) d.activeLayer = l;
return { layer: __layerInfo(l, l.name, 0, 0) };
""", {"layer": layer, "name": name, "visible": visible, "opacity": opacity, "fill_opacity": fill_opacity,
      "blend_mode": blend_mode, "clipped": clipped, "text": text, "select": select}, history=True)


@mcp.tool()
async def photoshop_transform_layer(layer: str = "", x: Optional[_NumFloat] = None, y: Optional[_NumFloat] = None,
                                    dx: _NumFloat = 0, dy: _NumFloat = 0, width: Optional[_NumFloat] = None,
                                    height: Optional[_NumFloat] = None, scale_percent: Optional[_NumFloat] = None,
                                    rotate: _NumFloat = 0) -> dict:
    """Di chuyển / co giãn / xoay layer (hoặc group). Đơn vị pixel.
    x, y: đưa góc trên-trái khung bao tới toạ độ này. dx, dy: dịch thêm.
    width/height: kích thước mới (chỉ một giá trị = giữ tỉ lệ); scale_percent: co giãn theo %. rotate: độ, quanh tâm."""
    if not isinstance(layer, str):
        return {"success": False, "error": "layer must be a string"}
    for param, val in (("x", x), ("y", y), ("dx", dx), ("dy", dy), ("rotate", rotate)):
        if val is not None and not _is_finite_num(val):
            return {"success": False, "error": f"{param} must be a finite number"}
    for param, val in (("width", width), ("height", height), ("scale_percent", scale_percent)):
        if val is not None and (not _is_finite_num(val) or val <= 0):
            return {"success": False, "error": f"{param} must be a finite number > 0"}
    if scale_percent is not None and (width is not None or height is not None):
        return {"success": False, "error": "Specify either scale_percent or width/height, not both"}
    return await jsx("Biến đổi layer", r"""
var d = __doc(), l = __find(d, ARGS.layer);
__transform(l, ARGS);
return { layer: __brief(l) };
""", {"layer": layer, "x": x, "y": y, "dx": dx, "dy": dy, "width": width, "height": height,
      "scale": scale_percent, "rotate": rotate}, history=True)


@mcp.tool()
async def photoshop_distort_layer(corners: list[list[_NumFloat]], layer: str = "") -> dict:
    """Bóp 4 góc layer (Distort / phối cảnh) — dùng để đặt vật lên mặt phẳng nghiêng như mặt đất, tường.
    corners: 4 điểm [x, y] pixel trên file, theo thứ tự góc trên-trái, trên-phải, dưới-phải, dưới-trái
    của khung bao hiện tại của layer. Smart Object vẫn là Smart Object (chỉnh lại được, không mất nét).
    Gọi lại nhiều lần được; mỗi lần tính theo khung bao lúc đó."""
    if (
        not isinstance(corners, list) or len(corners) != 4
        or any(not isinstance(c, (list, tuple)) or len(c) != 2 or not all(_is_finite_num(v) for v in c) for c in corners)
    ):
        return {"success": False, "error": "corners phải gồm 4 điểm [x, y]: trên-trái, trên-phải, dưới-phải, dưới-trái"}
    return await jsx("Bóp góc layer", r"""
var d = __doc(), l = __find(d, ARGS.layer);
if (l.typename == "LayerSet") throw new Error("Không bóp góc được group; chọn layer hoặc chuyển group thành Smart Object.");
if (l.isBackgroundLayer) throw new Error("Không bóp góc được layer Background (đổi tên hoặc mở khoá trước).");
__distort(l, ARGS.corners);
return { layer: __brief(l) };
""", {"layer": layer, "corners": corners}, history=True)


@mcp.tool()
async def photoshop_composite_object(
        layer: str, corners: Optional[list[list[_NumFloat]]] = None, x: Optional[_NumFloat] = None, y: Optional[_NumFloat] = None,
        width: Optional[_NumFloat] = None, rotate: _NumFloat = 0, light_angle: _NumFloat = 90, contact_opacity: _NumFloat = 80,
        ambient_opacity: _NumFloat = 15, cast_length: _NumFloat = 0, cast_opacity: _NumFloat = 40, tone_strength: _NumFloat = 1.0,
        tint_opacity: _NumFloat = 18, noise: _NumFloat = 4, blur: _NumFloat = 0, group_name: str = "",
        preview: bool = True) -> Any:
    """GHÉP VẬT VÀO ẢNH TRONG MỘT LẦN GỌI (dùng cái này thay vì tự dựng từng layer).
    Nhân bản `layer` (ẩn bản gốc, không xoá), gom vào group "Ghép <tên>" gồm:
      Hạt nhiễu / Ám màu môi trường / Hạ sáng (clip vào vật) > Vật (Smart Object) > Bóng tiếp xúc > Bóng tán xạ > [Bóng đổ].
    Màu nền quanh vật được lấy mẫu tự động để làm bóng và cân sáng.
    Đặt vị trí: x, y (góc trên-trái), width (giữ tỉ lệ), rotate (độ) làm trước; rồi corners (4 điểm [x,y]
      trên-trái, trên-phải, dưới-phải, dưới-trái) để bóp phối cảnh. Vật nằm bệt trên đất: nén dẹt chiều dọc bằng corners.
    light_angle: hướng ánh sáng TỚI, độ như Global Light (90 = từ trên xuống, 0 = từ phải, 180 = từ trái).
    cast_length: độ dài bóng đổ px (0 = không có; vật mỏng nằm bệt để 0). tone_strength: 0-1 mức hạ sáng vật cho khớp nền.
    tint_opacity: % ám màu nền lên vật. noise: % hạt nhiễu (0 = tắt). blur: px làm mềm vật cho khớp độ nét (0 = tắt).
    Làm lại: gọi lại với cùng layer gốc; group cũ cùng tên bị ẩn, tạo group mới.
    preview: trả kèm ảnh vùng quanh vật (đã ghép) để tự xem ngay, không cần xuất ảnh riêng."""
    if not isinstance(layer, str) or not layer.strip():
        return {"success": False, "error": "layer is required"}
    if corners is not None and (
        not isinstance(corners, list) or len(corners) != 4
        or any(not isinstance(c, (list, tuple)) or len(c) != 2 or not all(_is_finite_num(v) for v in c) for c in corners)
    ):
        return {"success": False, "error": "corners phải gồm 4 điểm [x, y] hữu hạn"}
    for param, val in (("x", x), ("y", y), ("rotate", rotate), ("light_angle", light_angle)):
        if val is not None and not _is_finite_num(val):
            return {"success": False, "error": f"{param} must be a finite number"}
    if width is not None and (not _is_finite_num(width) or width <= 0):
        return {"success": False, "error": "width must be a finite number > 0"}
    for param, val in (
        ("contact_opacity", contact_opacity), ("ambient_opacity", ambient_opacity),
        ("cast_opacity", cast_opacity), ("tint_opacity", tint_opacity),
    ):
        if not _is_finite_num(val) or not (0 <= val <= 100):
            return {"success": False, "error": f"{param} must be between 0 and 100"}
    if not _is_finite_num(tone_strength) or not (0 <= tone_strength <= 1):
        return {"success": False, "error": "tone_strength must be between 0 and 1"}
    for param, val in (("cast_length", cast_length), ("noise", noise), ("blur", blur)):
        if not _is_finite_num(val) or val < 0:
            return {"success": False, "error": f"{param} must be >= 0"}
    if not isinstance(group_name, str) or _has_control_chars(group_name):
        return {"success": False, "error": "group_name must be a string without control characters"}
    res = await jsx("Ghép vật", r"""
var d = __doc(), src = __find(d, ARGS.layer);
if (src.typename == "LayerSet") throw new Error("Chọn layer vật (Smart Object), không chọn group.");
if (src.isBackgroundLayer) throw new Error("Không thể ghép layer Background (chọn layer vật thể hoặc mở khoá/nhân bản trước).");
var gname = ARGS.group_name || ("Ghép " + src.name);
var all = __all(d, [], ""), hidden_old = [];
for (var i = 0; i < all.length; i++) if (all[i].l.typename == "LayerSet" && all[i].l.name == gname && all[i].l.visible) { all[i].l.visible = false; hidden_old.push(all[i].l.id); }
var obj = src.duplicate(); obj.name = "Vật"; obj.visible = true; src.visible = false;
var g = d.layerSets.add(); g.name = gname; g.move(src, ElementPlacement.PLACEBEFORE); obj.move(g, ElementPlacement.INSIDE);
__transform(obj, { x: ARGS.x, y: ARGS.y, width: ARGS.width, rotate: ARGS.rotate });
if (ARGS.corners) __distort(obj, ARGS.corners);
var b = obj.bounds, L = __px(b[0]), T = __px(b[1]), R = __px(b[2]), B = __px(b[3]), w = R - L, h = B - T;
if (w <= 0 || h <= 0) throw new Error("Vật rỗng sau khi biến đổi");
var size = Math.sqrt(w * h), W = __px(d.width), H = __px(d.height);
if (R <= 0 || B <= 0 || L >= W || T >= H) throw new Error("Vật nằm hoàn toàn ngoài khung hình canvas.");
// lấy mẫu màu nền quanh vật (ẩn vật khi lấy)
var ring = Math.max(8, size * 0.6);
obj.visible = false;
d.selection.select([[Math.max(0, L - ring), Math.max(0, T - ring)], [Math.min(W, R + ring), Math.max(0, T - ring)],
                    [Math.min(W, R + ring), Math.min(H, B + ring)], [Math.max(0, L - ring), Math.min(H, B + ring)]]);
var ground = __selMean(d); obj.visible = true;
if (!__selectAlpha(obj)) {
  try { d.selection.deselect(); } catch (_) {}
  throw new Error("Vật không có điểm ảnh đục nào trong khung hình canvas.");
}
var objc = __selMean(d); d.selection.deselect();
var gY = __lum(ground), oY = __lum(objc);
var a = ARGS.light_angle * Math.PI / 180, sdx = -Math.cos(a), sdy = Math.sin(a);
var sh = __rgb(Math.round(ground[0] * 0.2), Math.round(ground[1] * 0.2), Math.round(ground[2] * 0.2));
function under(name) { var l = d.artLayers.add(); l.name = name; l.move(obj, ElementPlacement.PLACEAFTER); return l; }
// layer phủ chồng dần lên trên (Hạ sáng > Ám màu > Hạt nhiễu); chèn xen vào giữa làm PS bỏ clip layer trên -> luôn đặt trên cùng chồng clip
var overTop = obj, overs = [];
function over(name) { d.activeLayer = overTop; var l = d.artLayers.add(); l.name = name; l.move(overTop, ElementPlacement.PLACEBEFORE); l.grouped = true; overTop = l; overs.push(l); return l; }
function fillFrom(l, spread, color) {
  try {
    if (!__selectAlpha(obj)) throw new Error("Vật không có điểm ảnh đục để tạo hiệu ứng.");
    if (spread > 0) d.selection.expand(UnitValue(spread, "px"));
    try { d.selection.bounds; } catch (_) { throw new Error("Vùng chọn rỗng khi tạo hiệu ứng."); }
    d.activeLayer = l;
    d.selection.fill(color);
  } finally {
    try { d.selection.deselect(); } catch (_) {}
  }
}
var made = {};
// bóng: tạo từ xa tới gần, mỗi layer mới nằm ngay dưới vật -> Bóng tiếp xúc sát vật nhất
if (ARGS.cast_length > 0) {
  var cst = under("Bóng đổ"); fillFrom(cst, 0, sh);
  cst.translate(sdx * ARGS.cast_length, sdy * ARGS.cast_length);
  cst.applyGaussianBlur(Math.max(1, ARGS.cast_length * 0.25)); cst.blendMode = BlendMode.MULTIPLY; cst.opacity = ARGS.cast_opacity; made.cast = cst.id;
}
if (ARGS.ambient_opacity > 0) {
  var amb = under("Bóng tán xạ"); fillFrom(amb, Math.max(1, size * 0.06), sh);
  amb.translate(sdx * size * 0.03, sdy * size * 0.03);
  amb.applyGaussianBlur(Math.max(1.5, size * 0.12)); amb.blendMode = BlendMode.MULTIPLY; amb.opacity = ARGS.ambient_opacity; made.ambient = amb.id;
}
if (ARGS.contact_opacity > 0) {
  var con = under("Bóng tiếp xúc"); fillFrom(con, 0, sh);
  var co = Math.max(1, size * 0.015);
  con.translate(sdx * co, sdy * co);
  con.applyGaussianBlur(Math.max(0.6, size * 0.012)); con.blendMode = BlendMode.MULTIPLY; con.opacity = ARGS.contact_opacity; made.contact = con.id;
}
// cân sáng + màu (clip vào vật)
var gc = __rgb(Math.round(ground[0]), Math.round(ground[1]), Math.round(ground[2]));
var darken = oY > gY ? Math.min(0.7, (oY - gY) / Math.max(oY, 1)) * ARGS.tone_strength : 0;
if (darken > 0.01) { var tn = over("Hạ sáng"); fillFrom(tn, 0, gc); tn.blendMode = BlendMode.MULTIPLY; tn.opacity = Math.round(darken * 100); made.tone = tn.id; }
if (ARGS.tint_opacity > 0 && d.mode != DocumentMode.GRAYSCALE && d.mode != DocumentMode.BITMAP) { var tt = over("Ám màu môi trường"); fillFrom(tt, 0, gc); tt.blendMode = BlendMode.COLORBLEND; tt.opacity = ARGS.tint_opacity; made.tint = tt.id; }
if (ARGS.noise > 0) {
  var nz = over("Hạt nhiễu"); fillFrom(nz, 2, __rgb(128, 128, 128));
  nz.applyAddNoise(ARGS.noise, NoiseDistribution.GAUSSIAN, true); nz.blendMode = BlendMode.OVERLAY; made.noise = nz.id;
}
if (ARGS.blur > 0) { d.activeLayer = obj; var gb = new ActionDescriptor(); gb.putUnitDouble(cTID("Rds "), cTID("#Pxl"), ARGS.blur); executeAction(cTID("GsnB"), gb, DialogModes.NO); }
for (var oi = 0; oi < overs.length; oi++) if (!overs[oi].grouped) overs[oi].grouped = true;
var unclipped = []; for (oi = 0; oi < overs.length; oi++) if (!overs[oi].grouped) unclipped.push(overs[oi].name);
if (unclipped.length) throw new Error("Không clip được: " + unclipped.join(", "));
d.activeLayer = obj;
return { group: __brief(g), object: __brief(obj), source_hidden: src.id, older_groups_hidden: hidden_old, layers: made,
         ground_rgb: [Math.round(ground[0]), Math.round(ground[1]), Math.round(ground[2])], object_lum: Math.round(oY),
         ground_lum: Math.round(gY), darken_percent: Math.round(darken * 100),
         bounds: { left: L, top: T, right: R, bottom: B } };
""", {"layer": layer, "corners": corners, "x": x, "y": y, "width": width, "rotate": rotate,
      "light_angle": light_angle, "contact_opacity": contact_opacity, "ambient_opacity": ambient_opacity,
      "cast_length": cast_length, "cast_opacity": cast_opacity, "tone_strength": tone_strength,
      "tint_opacity": tint_opacity, "noise": noise, "blur": blur, "group_name": group_name},
        history=True, timeout=max(TIMEOUT, 300))
    if not preview or not res.get("success"):
        return res
    bb = res["bounds"]
    w, h = bb["right"] - bb["left"], bb["bottom"] - bb["top"]
    m = max(150, 1.5 * max(w, h))
    region = [int(bb["left"] - m), int(bb["top"] - m), int(bb["right"] + m), int(bb["bottom"] + m)]
    with tempfile.TemporaryDirectory(prefix="ps_mcp_composite_") as tmpdir:
        path = str(Path(tmpdir) / "preview.png")
        ex = await photoshop_export_image(path, "png", max_size=900, region=region)
        if not ex.get("success"):
            res["preview_error"] = ex.get("error")
            return res
        data = Path(path).read_bytes()
    res["preview_note"] = "Ảnh kèm theo: vùng quanh vật (tối đa 900px). Xem toàn cảnh: photoshop_export_image max_size=1600."
    return [res, Image(data=data, format="png")]


@mcp.tool()
async def photoshop_subject_masks(
        boxes: list[dict], group_name: str = "Người thật", opacity: _NumFloat = 50,
        expand: _NumFloat = 0, seam: _NumFloat = 3, preview: bool = True) -> Any:
    """TẠO MASK NGƯỜI/VẬT HÀNG LOẠT TRONG MỘT LẦN GỌI (Select Subject theo từng khung).
    boxes: [{"name": "Tượng 1", "desc": "Lính vác gậy" (tuỳ chọn), "rect": [trái, trên, phải, dưới] (px),
             "z": số (tuỳ chọn, LỚN = ĐỨNG TRƯỚC), "color": [r,g,b] (tuỳ chọn),
             "group": "group có sẵn để đặt layer vào, không tạo group con" (tuỳ chọn)}].
    Cấu trúc mặc định: group `group_name` (dùng lại nếu đã có ở cấp trên cùng) > group "<name> – <desc>"
      > layer "Mask <name> (sửa mask ở đây)" (Solid Color, mờ `opacity`%, mỗi chủ thể 1 màu khác nhau).
    Mỗi khung: cắt riêng vùng đó (Select Subject chạy ở độ phân giải cao) -> mask đúng hình chủ thể, ngoài khung = đen.
    Che khuất: chủ thể có z nhỏ hơn (đứng sau) bị trừ phần mà chủ thể z lớn hơn che, nhưng giữ lại `seam` px
      chồng dưới mép chủ thể trước (mềm 1px) để không hở khe khi Generative Fill. Không cho z = không trừ.
      Nếu >60% chủ thể sau bị "che" thì Select Subject đã lấy dính cả hai: KHÔNG trừ, trả về trong
      `stuck_together` -> báo người dùng sửa tay mask chủ thể đứng trước (công cụ không tự tách được).
    Đồ cầm trên tay (gậy...) là một phần chủ thể; bóng dưới đất, người đi đường thì không -> nói người dùng sửa nếu dính.
    expand: nới mask thêm px (0 = giữ sát mép, nên để 0; nới vùng chọn lúc Generative Fill).
    Chủ thể chồng nhau trong cùng khung có thể bị lấy chung -> xem ảnh trả về, báo người dùng sửa tay trên mask.
    Chi tiết cần giữ sau Generative Fill (vd máu) nên tách thành layer riêng trong group của chủ thể đó.
    preview: trả kèm ảnh vùng chứa mọi khung (tối đa 1600px)."""
    if not isinstance(boxes, list) or not boxes:
        return {"success": False, "error": "boxes must be a non-empty list of dicts"}
    for idx, bx in enumerate(boxes):
        if not isinstance(bx, dict):
            return {"success": False, "error": f"boxes[{idx}] must be a dict"}
        rect = bx.get("rect")
        if (
            not isinstance(rect, (list, tuple)) or len(rect) != 4
            or not all(_is_finite_num(v) for v in rect)
            or rect[2] <= rect[0] or rect[3] <= rect[1]
        ):
            return {"success": False, "error": f"boxes[{idx}].rect must be [left, top, right, bottom] with right > left and bottom > top"}
        color = bx.get("color")
        if color is not None:
            if not isinstance(color, (list, tuple)) or len(color) != 3:
                return {"success": False, "error": f"boxes[{idx}].color must be [r, g, b]"}
            rgb_err = _validate_rgb(color[0], color[1], color[2], f"boxes[{idx}].color")
            if rgb_err:
                return {"success": False, "error": rgb_err}
        if bx.get("z") is not None and not _is_finite_num(bx.get("z")):
            return {"success": False, "error": f"boxes[{idx}].z must be a finite number"}
        for key in ("name", "desc", "group"):
            val = bx.get(key)
            if val is not None and (not isinstance(val, str) or _has_control_chars(val)):
                return {"success": False, "error": f"boxes[{idx}].{key} must be a string without control characters"}
    if not isinstance(group_name, str) or not group_name.strip() or _has_control_chars(group_name):
        return {"success": False, "error": "group_name must be a non-empty string without control characters"}
    if not _is_finite_num(opacity) or not (0 <= opacity <= 100):
        return {"success": False, "error": "opacity must be a finite number between 0 and 100"}
    if not _is_finite_num(expand) or expand < 0:
        return {"success": False, "error": "expand must be a finite number >= 0"}
    if not _is_finite_num(seam) or seam < 0:
        return {"success": False, "error": "seam must be a finite number >= 0"}
    res = await jsx("Tạo mask chủ thể", r"""
var d = __doc(), made = [], errs = [];
var palette = [[255,140,0],[0,170,255],[255,0,200],[255,0,0],[255,230,0],[0,255,120],[160,80,255],[0,230,230],[140,255,0],[255,110,150],[60,90,255],[200,150,90]];
var holder = null;
for (var i = 0; i < d.layerSets.length; i++) if (d.layerSets[i].name == ARGS.group_name) { holder = d.layerSets[i]; break; }
function lowFirst(s) { return s.charAt(0).toLowerCase() + s.substring(1); }
function maskRef() { var r = new ActionReference(); r.putEnumerated(cTID("Chnl"), cTID("Chnl"), cTID("Msk ")); return r; }
function maskToSel(l) { var ds = new ActionDescriptor(), r = new ActionReference(), t = new ActionReference();
  r.putProperty(cTID("Chnl"), cTID("fsel")); ds.putReference(cTID("null"), r);
  t.putEnumerated(cTID("Chnl"), cTID("Chnl"), cTID("Msk ")); t.putIdentifier(cTID("Lyr "), l.id); ds.putReference(cTID("T   "), t);
  executeAction(cTID("setd"), ds, DialogModes.NO); }
function solid(name, c3) {
  var ds = new ActionDescriptor(), ref = new ActionReference(); ref.putClass(sTID("contentLayer")); ds.putReference(cTID("null"), ref);
  var ly = new ActionDescriptor(), sc = new ActionDescriptor(), c = new ActionDescriptor();
  c.putDouble(cTID("Rd  "), c3[0]); c.putDouble(cTID("Grn "), c3[1]); c.putDouble(cTID("Bl  "), c3[2]);
  sc.putObject(cTID("Clr "), cTID("RGBC"), c); ly.putObject(cTID("Type"), sTID("solidColorLayer"), sc); ly.putString(cTID("Nm  "), name);
  ds.putObject(cTID("Usng"), sTID("contentLayer"), ly); executeAction(cTID("Mk  "), ds, DialogModes.NO); return d.activeLayer;
}
function selMask(l) { d.activeLayer = l; var ds = new ActionDescriptor(), ref = new ActionReference();
  ref.putEnumerated(cTID("Chnl"), cTID("Chnl"), cTID("Msk ")); ds.putReference(cTID("null"), ref); ds.putBoolean(cTID("MkVs"), false);
  executeAction(cTID("slct"), ds, DialogModes.NO); }
// ẩn các layer mask đã có của công cụ khi lấy mẫu (để lớp phủ màu không làm sai Select Subject)
var all = __all(d, [], ""), hid = [];
for (var i = 0; i < all.length; i++) { var l = all[i].l; if (l.typename == "ArtLayer" && l.visible && /^Mask /.test(l.name)) { l.visible = false; hid.push(l); } }
var occl = [], stuck = [];
function selArea() {   // diện tích vùng chọn hiện tại (px, tính cả độ mờ)
  var ch = null;
  try {
    ch = d.channels.add();
    d.selection.store(ch, SelectionType.REPLACE);
    var h = ch.histogram, s = 0;
    for (var k = 1; k < 256; k++) s += h[k] * k / 255;
    return s;
  } finally {
    if (ch) try { ch.remove(); } catch (_) {}
    try { d.activeChannels = d.componentChannels; } catch (_) {}
  }
}
try {
  for (var i = 0; i < ARGS.boxes.length; i++) {
    var bx = ARGS.boxes[i], r = bx.rect, L = Math.max(0, r[0]), T = Math.max(0, r[1]), R = Math.min(__px(d.width), r[2]), B = Math.min(__px(d.height), r[3]);
    var c = null, tmpD = null;
    try {
      if (R <= L || B <= T) throw new Error("Box rect is outside document canvas");
      app.activeDocument = d;
      c = d.duplicate("tmp_mask_" + i, true); app.activeDocument = c;   // đừng sửa d khi c đang mở: d sẽ nhảy lên trước
      c.crop([UnitValue(L, "px"), UnitValue(T, "px"), UnitValue(R, "px"), UnitValue(B, "px")]);
      var ds = new ActionDescriptor(); ds.putBoolean(sTID("sampleAllLayers"), false); executeAction(sTID("autoCutout"), ds, DialogModes.NO);
      var hasSel = false;
      try { c.selection.bounds; hasSel = true; } catch (_) {}
      if (!hasSel) throw new Error("No subject detected in box");
      if (ARGS.expand > 0) c.selection.expand(UnitValue(ARGS.expand, "px"));
      var tmpC = c.artLayers.add();
      c.selection.fill(__rgb(255, 255, 255));
      var tb; try { tb = tmpC.bounds; } catch (_) { throw new Error("Empty subject mask after selection fill"); }
      if (__px(tb[2]) <= __px(tb[0]) || __px(tb[3]) <= __px(tb[1])) throw new Error("Empty subject mask after selection fill");
      tmpD = tmpC.duplicate(d, ElementPlacement.PLACEATBEGINNING);
      c.close(SaveOptions.DONOTSAVECHANGES); c = null;
      app.activeDocument = d;
      if (L !== 0 || T !== 0) tmpD.translate(UnitValue(L, "px"), UnitValue(T, "px"));
      var g, nm = bx.name || ("Chủ thể " + (i + 1));
      if (bx.group) {
        g = __find(d, bx.group);
        if (g.typename != "LayerSet") throw new Error("group is not a LayerSet: " + bx.group);
      } else {
        if (!holder) { holder = d.layerSets.add(); holder.name = ARGS.group_name; }
        g = holder.layerSets.add(); g.name = nm + (bx.desc ? " – " + bx.desc : "");
      }
      d.selection.deselect(); d.activeLayer = g;
      var s = solid("Mask " + lowFirst(nm) + " (sửa mask ở đây)", bx.color || palette[i % palette.length]);
      if (s.parent != g) s.move(g, ElementPlacement.INSIDE);
      s.opacity = ARGS.opacity;
      if (!__selectAlpha(tmpD)) throw new Error("Empty subject mask after placement");
      tmpD.remove(); tmpD = null;
      d.activeLayer = s;
      var rd = new ActionDescriptor(); rd.putReference(cTID("null"), maskRef()); executeAction(cTID("Dlt "), rd, DialogModes.NO);
      var md = new ActionDescriptor(); md.putClass(cTID("Nw  "), cTID("Chnl")); md.putReference(cTID("At  "), maskRef());
      md.putEnumerated(cTID("Usng"), cTID("UsrM"), cTID("RvlS")); executeAction(cTID("Mk  "), md, DialogModes.NO);
      d.selection.deselect();
      made.push({ name: s.name, subject: nm, id: s.id, group: g.name, rect: [L, T, R, B], z: (typeof bx.z == "number") ? bx.z : null, _l: s });
    } catch (e) {
      errs.push({ box: i, name: bx.name, error: String(e.message || e) });
    } finally {
      if (tmpD) try { tmpD.remove(); } catch (_) {}
      if (c) try { c.close(SaveOptions.DONOTSAVECHANGES); } catch (_) {}
      try { app.activeDocument = d; } catch (_) {}
    }
  }
  // che khuất: trừ chủ thể đứng trước (z lớn) khỏi mask chủ thể đứng sau, chừa `seam` px chồng mép
  for (var a = 0; a < made.length; a++) for (var b = 0; b < made.length; b++) {
    var A = made[a], B = made[b];
    if (A.z === null || B.z === null || !(B.z > A.z)) continue;
    if (A.rect[2] <= B.rect[0] || B.rect[2] <= A.rect[0] || A.rect[3] <= B.rect[1] || B.rect[3] <= A.rect[1]) continue;
    var tB = null;
    try {
      // đo trước: nếu chủ thể trước "nuốt" gần hết chủ thể sau = Select Subject lấy dính cả hai -> không trừ, báo sửa tay
      maskToSel(A._l);
      var hasA = false;
      try { d.selection.bounds; hasA = true; } catch (_) {}
      if (!hasA) continue;
      var aArea = selArea();
      tB = d.channels.add(); maskToSel(B._l);
      var hasB = false;
      try { d.selection.bounds; hasB = true; } catch (_) {}
      if (!hasB) continue;
      if (ARGS.seam > 0) d.selection.contract(UnitValue(ARGS.seam, "px"));
      var hasBContracted = false;
      try { d.selection.bounds; hasBContracted = true; } catch (_) {}
      if (!hasBContracted) continue;
      d.selection.feather(UnitValue(1, "px")); d.selection.store(tB, SelectionType.REPLACE);
      maskToSel(A._l); d.selection.load(tB, SelectionType.INTERSECT); d.activeChannels = d.componentChannels;
      var hasInt = false;
      try { d.selection.bounds; hasInt = true; } catch (_) {}
      var ov = hasInt ? selArea() : 0, ratio = aArea > 0 ? ov / aArea : 1;
      if (ratio > ARGS.max_cover) {
        stuck.push(B.subject + " lấy dính cả " + A.subject + " (" + Math.round(ratio * 100) + "%) -> sửa tay: xoá phần " + A.subject + " khỏi mask " + B.subject);
      } else if (ov > 0) {
        d.selection.load(tB, SelectionType.REPLACE); d.activeChannels = d.componentChannels;
        selMask(A._l); d.selection.fill(__rgb(0, 0, 0));
        occl.push(A.subject + " bị " + B.subject + " che " + Math.round(ratio * 100) + "%");
      }
    } catch (e) {
      errs.push({ name: A.name, error: "trừ che khuất: " + String(e.message || e) });
    } finally {
      try { d.selection.deselect(); } catch (_) {}
      if (tB) try { tB.remove(); } catch (_) {}
      try { d.activeChannels = d.componentChannels; } catch (_) {}
    }
  }
} finally {
  for (var hi = 0; hi < hid.length; hi++) try { hid[hi].visible = true; } catch (_) {}
}
for (var i = 0; i < made.length; i++) delete made[i]._l;
var u = [1e9, 1e9, 0, 0];
for (var i = 0; i < made.length; i++) { var q = made[i].rect; u = [Math.min(u[0], q[0]), Math.min(u[1], q[1]), Math.max(u[2], q[2]), Math.max(u[3], q[3])]; }
return { masks: made, errors: errs, occlusion: occl, stuck_together: stuck, union: made.length ? u : null,
         note: "Sửa: tô đen/trắng trên ô mask của từng layer. Nạp vùng chọn: Ctrl+bấm ô mask. Tắt layer phủ màu trước khi Generative Fill." };
""", {"boxes": boxes, "group_name": group_name, "opacity": opacity, "expand": expand, "seam": seam, "max_cover": 0.6},
        history=True, timeout=max(TIMEOUT, 600))
    if not preview or not res.get("success") or not res.get("union"):
        return res
    u = res["union"]
    m = 60
    with tempfile.TemporaryDirectory(prefix="ps_mcp_masks_") as tmpdir:
        path = str(Path(tmpdir) / "preview.jpg")
        ex = await photoshop_export_image(path, "jpg", max_size=1600, region=[u[0] - m, u[1] - m, u[2] + m, u[3] + m])
        if not ex.get("success"):
            res["preview_error"] = ex.get("error")
            return res
        data = Path(path).read_bytes()
    res["preview_note"] = "Ảnh kèm theo: vùng chứa mọi khung mask (tối đa 1600px)."
    return [res, Image(data=data, format="jpeg")]


@mcp.tool()
async def photoshop_duplicate_layer(layer: str = "", new_name: str = "", to_document: str = "") -> dict:
    """Nhân bản layer/group (bản sao nằm ngay trên bản gốc, giữ mask).
    to_document: tên file đang mở khác để chép sang (rỗng = cùng file)."""
    if not isinstance(layer, str):
        return {"success": False, "error": "layer must be a string"}
    if not isinstance(new_name, str) or _has_control_chars(new_name):
        return {"success": False, "error": "new_name must be a string without control characters"}
    if not isinstance(to_document, str) or _has_control_chars(to_document):
        return {"success": False, "error": "to_document must be a string without control characters"}
    return await jsx("Nhân bản layer", r"""
var d = __doc(), l = __find(d, ARGS.layer), n;
if (ARGS.to_document) {
  var t = null; for (var i = 0; i < app.documents.length; i++) if (app.documents[i].name == ARGS.to_document) t = app.documents[i];
  if (!t) throw new Error("Document not open: " + ARGS.to_document);
  if (t == d) {
    n = l.duplicate();
    if (ARGS.new_name) n.name = ARGS.new_name;
  } else {
    app.activeDocument = t;
    n = __suspend(t, "Nhân bản layer", function () {
      app.activeDocument = d;
      var dup;
      try {
        dup = l.duplicate(t, ElementPlacement.PLACEATBEGINNING);
      } finally {
        app.activeDocument = t;
      }
      if (ARGS.new_name) dup.name = ARGS.new_name;
      return dup;
    });
  }
} else {
  n = l.duplicate();
  if (ARGS.new_name) n.name = ARGS.new_name;
}
return { layer: __brief(n) };
""", {"layer": layer, "new_name": new_name, "to_document": to_document}, history=not bool(to_document))


@mcp.tool()
async def photoshop_delete_layer(layer: str) -> dict:
    """Xoá layer/group (id, tên hoặc đường dẫn). Có thể hoàn tác bằng photoshop_undo."""
    if not isinstance(layer, str) or not layer.strip():
        return {"success": False, "error": "layer is required (non-empty id, name, or path)"}
    return await jsx("Xoá layer", r"""
var d = __doc(), l = __find(d, ARGS.layer);
if (l.isBackgroundLayer) throw new Error("Cannot delete Background layer");
if (l.parent == d && d.layers.length <= 1) throw new Error("Cannot delete the only remaining top-level layer");
var info = __brief(l); l.remove(); return { deleted: info };
""", {"layer": layer}, history=True)


@mcp.tool()
async def photoshop_arrange_layer(layer: str, placement: Literal["above", "below", "inside", "top", "bottom"],
                                  target: str = "") -> dict:
    """Đổi thứ tự layer. above/below: đặt trên/dưới `target`; inside: cho vào group `target`;
    top/bottom: lên trên cùng / xuống dưới cùng của file."""
    if not isinstance(layer, str) or not layer.strip():
        return {"success": False, "error": "layer is required (non-empty id, name, or path)"}
    if placement not in ("above", "below", "inside", "top", "bottom"):
        return {"success": False, "error": f"Unknown placement: {placement}"}
    if not isinstance(target, str):
        return {"success": False, "error": "target must be a string"}
    return await jsx("Sắp xếp layer", r"""
var d = __doc(), l = __find(d, ARGS.layer), p = ARGS.placement, t;
if (l.isBackgroundLayer) throw new Error("Cannot move Background layer");
if (p == "top") {
  if (l.parent != d || d.layers[0].id != l.id) l.move(d.layers[0], ElementPlacement.PLACEBEFORE);
} else if (p == "bottom") {
  var last = d.layers[d.layers.length - 1];
  if (last.isBackgroundLayer) {
    if (d.layers.length < 2 || l.parent != d || d.layers[d.layers.length - 2].id != l.id) {
      l.move(last, ElementPlacement.PLACEBEFORE);
    }
  } else if (l.parent != d || last.id != l.id) {
    l.move(last, ElementPlacement.PLACEAFTER);
  }
} else {
  if (!__has(ARGS.target)) throw new Error("target is required for " + p);
  t = __find(d, ARGS.target);
  if (p == "below" && t.isBackgroundLayer) throw new Error("Cannot place a layer below the Background layer");
  if (l.id == t.id) {
    if (p == "inside") throw new Error("Cannot move a group into itself");
    return { layer: __brief(l) };
  }
  var cur = t.parent;
  while (cur && cur != d) {
    if (cur.id == l.id) throw new Error("Cannot move a group into itself or its descendant");
    cur = cur.parent;
  }
  if (p == "inside") {
    if (t.typename != "LayerSet") throw new Error("target is not a group");
    l.move(t, ElementPlacement.INSIDE);
  } else {
    l.move(t, p == "above" ? ElementPlacement.PLACEBEFORE : ElementPlacement.PLACEAFTER);
  }
}
return { layer: __brief(l) };
""", {"layer": layer, "placement": placement, "target": target}, history=True)


# ---------------------------------------------------------------- vùng chọn & mask

@mcp.tool()
async def photoshop_select(mode: Literal["rect", "ellipse", "all", "none", "invert", "layer_pixels"],
                           x: _NumFloat = 0, y: _NumFloat = 0, width: _NumFloat = 0, height: _NumFloat = 0,
                           layer: str = "", feather: _NumFloat = 0,
                           combine: Literal["replace", "add", "subtract", "intersect"] = "replace") -> dict:
    """Tạo vùng chọn. rect/ellipse: theo x, y, width, height (px). layer_pixels: chọn theo phần có điểm ảnh của layer.
    combine: thay mới / cộng / trừ / giao với vùng chọn cũ (cho rect, ellipse, layer_pixels)."""
    if mode not in ("rect", "ellipse", "all", "none", "invert", "layer_pixels"):
        return {"success": False, "error": f"Unknown mode: {mode}"}
    if combine not in ("replace", "add", "subtract", "intersect"):
        return {"success": False, "error": f"Unknown combine: {combine}"}
    for param, val in (("x", x), ("y", y), ("width", width), ("height", height), ("feather", feather)):
        if not _is_finite_num(val):
            return {"success": False, "error": f"{param} must be a finite number"}
    if feather < 0:
        return {"success": False, "error": "feather must be >= 0"}
    if mode in ("rect", "ellipse") and (width <= 0 or height <= 0):
        return {"success": False, "error": "width/height must be > 0"}
    if not isinstance(layer, str):
        return {"success": False, "error": "layer must be a string"}
    return await jsx("Vùng chọn", r"""
var d = __doc(), m = ARGS.mode;
var st = { replace: SelectionType.REPLACE, add: SelectionType.EXTEND, subtract: SelectionType.DIMINISH, intersect: SelectionType.INTERSECT }[ARGS.combine];
if (m == "all") d.selection.selectAll();
else if (m == "none") d.selection.deselect();
else if (m == "invert") {
  var hasSelInv = false;
  try { d.selection.bounds; hasSelInv = true; } catch (_) {}
  if (!hasSelInv) throw new Error("Cannot invert: no active selection");
  d.selection.invert();
}
else if (m == "rect") { var x = ARGS.x, y = ARGS.y, w = ARGS.width, h = ARGS.height; if (w <= 0 || h <= 0) throw new Error("width/height must be > 0"); d.selection.select([[x, y], [x + w, y], [x + w, y + h], [x, y + h]], st, ARGS.feather, true); }
else if (m == "ellipse") {
  if (ARGS.width <= 0 || ARGS.height <= 0) throw new Error("width/height must be > 0");
  var ev = { replace: "setd", add: "AddT", subtract: "SbtF", intersect: "IntW" }[ARGS.combine];
  var desc = new ActionDescriptor(), ref = new ActionReference(); ref.putProperty(cTID("Chnl"), cTID("fsel")); desc.putReference(cTID("null"), ref);
  var r = new ActionDescriptor(); r.putUnitDouble(cTID("Top "), cTID("#Pxl"), ARGS.y); r.putUnitDouble(cTID("Left"), cTID("#Pxl"), ARGS.x);
  r.putUnitDouble(cTID("Btom"), cTID("#Pxl"), ARGS.y + ARGS.height); r.putUnitDouble(cTID("Rght"), cTID("#Pxl"), ARGS.x + ARGS.width);
  desc.putObject(cTID("T   "), cTID("Elps"), r); if (ARGS.feather > 0) desc.putUnitDouble(cTID("Fthr"), cTID("#Pxl"), ARGS.feather);
  desc.putBoolean(cTID("AntA"), true); executeAction(cTID(ev), desc, DialogModes.NO);
}
else if (m == "layer_pixels") {
  var tgt = __find(d, ARGS.layer);
  if (ARGS.combine == "replace" && ARGS.feather == 0) {
    __selectAlpha(tgt);
  } else {
    var prevCh = null, newCh = null, hadPrev = false;
    try {
      try { d.selection.bounds; hadPrev = true; } catch (_) {}
      if (hadPrev) {
        prevCh = d.channels.add();
        d.selection.store(prevCh, SelectionType.REPLACE);
      }
      var hasLayerSel = __selectAlpha(tgt);
      if (hasLayerSel && ARGS.feather > 0) {
        d.selection.feather(UnitValue(ARGS.feather, "px"));
        try { d.selection.bounds; } catch (_) { hasLayerSel = false; }
      }
      if (ARGS.combine == "replace") {
        if (!hasLayerSel) try { d.selection.deselect(); } catch (_) {}
      } else if (ARGS.combine == "add") {
        if (hadPrev) {
          if (hasLayerSel) {
            newCh = d.channels.add();
            d.selection.store(newCh, SelectionType.REPLACE);
            d.selection.load(prevCh, SelectionType.REPLACE);
            d.selection.load(newCh, SelectionType.EXTEND);
          } else {
            d.selection.load(prevCh, SelectionType.REPLACE);
          }
        }
      } else if (ARGS.combine == "subtract") {
        if (!hadPrev) {
          try { d.selection.deselect(); } catch (_) {}
        } else if (hasLayerSel) {
          newCh = d.channels.add();
          d.selection.store(newCh, SelectionType.REPLACE);
          d.selection.load(prevCh, SelectionType.REPLACE);
          d.selection.load(newCh, SelectionType.DIMINISH);
        } else {
          d.selection.load(prevCh, SelectionType.REPLACE);
        }
      } else if (ARGS.combine == "intersect") {
        if (!hadPrev || !hasLayerSel) {
          try { d.selection.deselect(); } catch (_) {}
        } else {
          newCh = d.channels.add();
          d.selection.store(newCh, SelectionType.REPLACE);
          d.selection.load(prevCh, SelectionType.REPLACE);
          d.selection.load(newCh, SelectionType.INTERSECT);
        }
      }
    } finally {
      if (newCh) try { newCh.remove(); } catch (_) {}
      if (prevCh) try { prevCh.remove(); } catch (_) {}
      try { d.activeChannels = d.componentChannels; } catch (_) {}
    }
  }
}
var sb = null;
try {
  sb = d.selection.bounds;
} catch (e) {
  var _docName = null;
  try { _docName = d.name; } catch (_) {}
  if (!_docName || !app.documents.length) throw e;
  var msg = String(e && e.message ? e.message : e);
  var num = (e && typeof e.number === "number") ? e.number : null;
  if (/modal|busy|cancel|bận/i.test(msg) || num === 9 || num === 8007) throw e;
  if (num === 8800 || /no selection|no pixels|no such element|selection.*not.*available|not currently available|empty/i.test(msg)) {
    return { has_selection: false };
  }
  throw e;
}
return { has_selection: true, bounds: { left: __px(sb[0]), top: __px(sb[1]), right: __px(sb[2]), bottom: __px(sb[3]) } };
""", {"mode": mode, "x": x, "y": y, "width": width, "height": height, "layer": layer, "feather": feather,
      "combine": combine}, history=True)


@mcp.tool()
async def photoshop_layer_mask(layer: str = "",
                               action: Literal["reveal_all", "hide_all", "from_selection", "delete", "apply",
                                               "to_selection", "enable", "disable"] = "from_selection") -> dict:
    """Mask của layer. reveal_all/hide_all/from_selection: tạo mask (trắng / đen / theo vùng chọn hiện tại);
    nếu layer đã có mask thì mask cũ bị thay (layer màu / adjustment luôn có sẵn mask trắng).
    delete: xoá mask; apply: áp mask vào ảnh; to_selection: nạp mask thành vùng chọn; enable/disable: bật/tắt mask."""
    return await jsx("Mask layer", r"""
var d = __doc(), l = __find(d, ARGS.layer), a = ARGS.action; d.activeLayer = l;
var has = __getBool(l.id, "hasUserMask"), replaced = false;
function maskRef() { var r = new ActionReference(); r.putEnumerated(cTID("Chnl"), cTID("Chnl"), cTID("Msk ")); return r; }
if (a == "reveal_all" || a == "hide_all" || a == "from_selection") {
  var u = { reveal_all: "RvlA", hide_all: "HdAl", from_selection: "RvlS" }[a];
  if (a == "from_selection") { try { d.selection.bounds; } catch (e) { throw new Error("No active selection"); } }
  if (has) { var rd = new ActionDescriptor(); rd.putReference(cTID("null"), maskRef()); executeAction(cTID("Dlt "), rd, DialogModes.NO); replaced = true; }
  var desc = new ActionDescriptor(); desc.putClass(cTID("Nw  "), cTID("Chnl")); desc.putReference(cTID("At  "), maskRef());
  desc.putEnumerated(cTID("Usng"), cTID("UsrM"), cTID(u)); executeAction(cTID("Mk  "), desc, DialogModes.NO);
} else {
  if (!has) throw new Error("Layer has no mask");
  if (a == "delete" || a == "apply") { var dd = new ActionDescriptor(); dd.putReference(cTID("null"), maskRef()); if (a == "apply") dd.putBoolean(cTID("Aply"), true); executeAction(cTID("Dlt "), dd, DialogModes.NO); }
  else if (a == "to_selection") { var sd = new ActionDescriptor(), sr = new ActionReference(); sr.putProperty(cTID("Chnl"), cTID("fsel")); sd.putReference(cTID("null"), sr); sd.putReference(cTID("T   "), maskRef()); executeAction(cTID("setd"), sd, DialogModes.NO); }
  else { var ed = new ActionDescriptor(), er = new ActionReference(); er.putEnumerated(cTID("Lyr "), cTID("Ordn"), cTID("Trgt")); ed.putReference(cTID("null"), er);
    var p = new ActionDescriptor(); p.putBoolean(cTID("UsrM"), a == "enable"); ed.putObject(cTID("T   "), cTID("Lyr "), p); executeAction(cTID("setd"), ed, DialogModes.NO); }
}
return { layer: __brief(l), has_mask: __getBool(l.id, "hasUserMask"), replaced_existing_mask: replaced };
""", {"layer": layer, "action": action}, history=True)


# ---------------------------------------------------------------- lịch sử & script

@mcp.tool()
async def photoshop_undo(steps: _NumInt = 1, redo: bool = False) -> dict:
    """Hoàn tác (hoặc làm lại nếu redo=True) `steps` bước trong History. Mỗi lệnh sửa của MCP này là 1 bước."""
    if not _is_int_value(steps) or steps < 1:
        return {"success": False, "error": "steps must be an integer >= 1"}
    if not isinstance(redo, bool):
        return {"success": False, "error": "redo must be a boolean"}
    return await jsx("undo", r"""
var d = __doc(), h = d.historyStates, cur = d.activeHistoryState, idx = -1;
for (var i = 0; i < h.length; i++) if (h[i] == cur) { idx = i; break; }
var to = ARGS.redo ? idx + ARGS.steps : idx - ARGS.steps; to = Math.max(0, Math.min(h.length - 1, to));
d.activeHistoryState = h[to]; return { history_state: h[to].name, index: to, total: h.length };
""", {"steps": steps, "redo": redo})


@mcp.tool()
async def photoshop_execute_jsx(script: str, timeout_seconds: _NumFloat = 0) -> dict:
    """Chạy JavaScript (ExtendScript/JSX) tuỳ ý trong Photoshop cho việc các công cụ khác chưa có.
    Trả về giá trị biểu thức cuối, hoặc giá trị `return` (nếu script có return ở cấp ngoài cùng).
    Có sẵn: JSON.stringify/parse, cTID(), sTID(); đơn vị thước tạm đặt là pixel khi chạy; hộp thoại bị tắt.
    Hàm tiện ích: __find(doc, idOrNameOrPath) tìm layer, __brief(layer), __px(UnitValue), __rgb(r,g,b),
    __transform(layer, {x,y,dx,dy,width,height,scale,rotate}).
    Việc nhiều bước nên gộp vào một script và bọc doc.suspendHistory(...) để thành 1 bước Undo.
    Chuyển layer vào group: dùng ElementPlacement.INSIDE (PLACEATEND với group sẽ lỗi).
    Đặt PS_DISABLE_RAW_JSX=1 để tắt công cụ này khi chạy trong môi trường hạn chế.
    timeout_seconds: 0 = mặc định của server."""
    if os.environ.get("PS_DISABLE_RAW_JSX", "").strip() == "1":
        return {
            "success": False,
            "error": "photoshop_execute_jsx is disabled (PS_DISABLE_RAW_JSX=1). Use dedicated photoshop_* tools instead.",
            "code": "raw_jsx_disabled",
        }
    if not isinstance(script, str):
        return {"success": False, "error": "script must be a string"}
    if not _is_finite_num(timeout_seconds) or timeout_seconds < 0:
        return {"success": False, "error": "timeout_seconds must be a finite number >= 0"}
    wrap = _has_top_level_return(script)
    return await jsx("script", r"""
var c = ARGS.code;
return ARGS.wrap ? eval("(function(){" + c + "\n})()") : eval(c);
""", {"code": script, "wrap": wrap}, timeout=timeout_seconds or TIMEOUT)


# ---------------------------------------------------------------- adjustment, geometry, text & smart tools (R2)

@mcp.tool()
async def photoshop_create_adjustment_layer(
    adjustment_type: Literal[
        "curves",
        "levels",
        "hue_saturation",
        "color_balance",
        "brightness_contrast",
        "vibrance",
        "black_and_white",
        "exposure",
        "gradient_map",
        "photo_filter",
    ],
    name: str = "",
    clipped: bool = False,
    opacity: _NumFloat = 100,
    params: Optional[dict[str, Any]] = None,
    layer: str = "",
) -> dict:
    """Tạo Adjustment Layer (10 loại: curves, levels, hue_saturation, color_balance, brightness_contrast,
    vibrance, black_and_white, exposure, gradient_map, photo_filter).
    clipped=True tạo clipping mask lên `layer` (hoặc layer đang chọn); không clip được lên layer Background.
    params theo từng loại:
      - curves: {points: [[x,y],...]} hoặc {channels: {composite|red|green|blue|...: [[x,y],...]}}
      - levels: {input_black, input_white, gamma, output_black, output_white, channel} hoặc {channels: {...}}
      - hue_saturation: {colorize, hue, saturation, lightness, ranges: {reds|yellows|greens|cyans|blues|magentas: {...}}}
      - color_balance: {shadows: [r,g,b], midtones: [r,g,b], highlights: [r,g,b], preserve_luminosity}
      - brightness_contrast: {brightness, contrast, use_legacy}
      - vibrance: {vibrance, saturation}
      - black_and_white: {red, yellow, green, cyan, blue, magenta, use_tint, tint_color: [r,g,b]}
      - exposure: {exposure, offset, gamma}
      - gradient_map: {stops: [{color: [r,g,b], location: 0..100, midpoint: 5..95}], dither, reverse, gradient_name}
      - photo_filter: {preset | color: [r,g,b], density: 1..100, preserve_luminosity}"""
    adj_norm = adjustment_type.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(adjustment_type, str) else ""
    if adj_norm not in _ADJUSTMENT_TYPES:
        return {"success": False, "error": f"Unknown adjustment_type: {adjustment_type}"}
    if not isinstance(name, str) or _has_control_chars(name):
        return {"success": False, "error": "name must be a string without control characters"}
    if not isinstance(clipped, bool):
        return {"success": False, "error": "clipped must be a boolean"}
    if not _is_finite_num(opacity) or not (0 <= opacity <= 100):
        return {"success": False, "error": "opacity must be a finite number between 0 and 100"}
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    if params is not None and not isinstance(params, dict):
        return {"success": False, "error": "params must be a dict or null"}
    try:
        clean_params = _validate_adjustment_params(adj_norm, params or {})
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    return await jsx("Tạo lớp điều chỉnh", r"""
var d = __doc(), at = ARGS.adjustment_type, P = ARGS.params;
var m = d.mode, bpc = d.bitsPerChannel;
if (m == DocumentMode.BITMAP || m == DocumentMode.INDEXEDCOLOR || m == DocumentMode.MULTICHANNEL) {
  throw new Error("Adjustment layers are not supported in " + __enum(m, "DocumentMode.") + " mode");
}
if (m == DocumentMode.GRAYSCALE || m == DocumentMode.DUOTONE) {
  if (at == "hue_saturation" || at == "color_balance" || at == "vibrance" || at == "black_and_white" || at == "photo_filter") {
    throw new Error("Adjustment '" + at + "' is not supported in " + __enum(m, "DocumentMode.") + " mode");
  }
  if (m == DocumentMode.GRAYSCALE && bpc == BitsPerChannelType.THIRTYTWO && at == "gradient_map") {
    throw new Error("Adjustment 'gradient_map' is not supported in 32-bit Grayscale mode");
  }
}
if ((m == DocumentMode.CMYK || m == DocumentMode.LAB) && (at == "vibrance" || at == "black_and_white" || at == "exposure")) {
  throw new Error("Adjustment '" + at + "' is not supported in " + __enum(m, "DocumentMode.") + " mode");
}
if (m == DocumentMode.RGB && bpc == BitsPerChannelType.THIRTYTWO) {
  if (at == "vibrance" || at == "black_and_white" || at == "color_balance" || at == "gradient_map") {
    throw new Error("Adjustment '" + at + "' is not supported in 32-bit RGB mode");
  }
}
if (ARGS.layer) {
  var tgt = __find(d, ARGS.layer);
  __selectIds([tgt.id]);
}
var anchor = d.activeLayer;
if (ARGS.clipped && anchor.isBackgroundLayer) {
  throw new Error("Cannot clip adjustment layer to Background layer (rename or unlock Background first)");
}
var desc = new ActionDescriptor(), ref = new ActionReference();
ref.putClass(cTID("AdjL"));
desc.putReference(cTID("null"), ref);
var adjLayer = new ActionDescriptor();
if (ARGS.name) adjLayer.putString(cTID("Nm  "), ARGS.name);
var td, adjList, i, j;
if (at == "curves") {
  td = new ActionDescriptor();
  td.putEnumerated(sTID("presetKind"), sTID("presetKindType"), sTID("presetKindCustom"));
  adjList = new ActionList();
  for (i = 0; i < P.entries.length; i++) {
    var ce = P.entries[i], crvDesc = new ActionDescriptor(), chRef = new ActionReference();
    chRef.putEnumerated(cTID("Chnl"), cTID("Chnl"), __adjChannel(ce.channel, m));
    crvDesc.putReference(cTID("Chnl"), chRef);
    var ptList = new ActionList();
    for (j = 0; j < ce.points.length; j++) {
      var pt = new ActionDescriptor();
      pt.putDouble(cTID("Hrzn"), ce.points[j][0]);
      pt.putDouble(cTID("Vrtc"), ce.points[j][1]);
      ptList.putObject(cTID("Pnt "), pt);
    }
    crvDesc.putList(cTID("Crv "), ptList);
    adjList.putObject(cTID("CrvA"), crvDesc);
  }
  td.putList(cTID("Adjs"), adjList);
  adjLayer.putObject(cTID("Type"), cTID("Crvs"), td);
} else if (at == "levels") {
  td = new ActionDescriptor();
  td.putEnumerated(sTID("presetKind"), sTID("presetKindType"), sTID("presetKindCustom"));
  adjList = new ActionList();
  for (i = 0; i < P.entries.length; i++) {
    var le = P.entries[i], ld = new ActionDescriptor(), lChRef = new ActionReference();
    lChRef.putEnumerated(cTID("Chnl"), cTID("Chnl"), __adjChannel(le.channel, m));
    ld.putReference(cTID("Chnl"), lChRef);
    var inL = new ActionList();
    inL.putInteger(le.input_black);
    inL.putInteger(le.input_white);
    ld.putList(cTID("Inpt"), inL);
    ld.putDouble(cTID("Gmm "), le.gamma);
    var outL = new ActionList();
    outL.putInteger(le.output_black);
    outL.putInteger(le.output_white);
    ld.putList(cTID("Otpt"), outL);
    adjList.putObject(cTID("LvlA"), ld);
  }
  td.putList(cTID("Adjs"), adjList);
  adjLayer.putObject(cTID("Type"), cTID("Lvls"), td);
} else if (at == "hue_saturation") {
  td = new ActionDescriptor();
  td.putBoolean(cTID("Clrz"), !!P.colorize);
  adjList = new ActionList();
  var hstMaster = new ActionDescriptor();
  if (P.colorize) hstMaster.putEnumerated(cTID("Chnl"), cTID("Chnl"), cTID("Cmps"));
  hstMaster.putInteger(cTID("H   "), Math.round(P.hue));
  hstMaster.putInteger(cTID("Strt"), Math.round(P.saturation));
  hstMaster.putInteger(cTID("Lght"), Math.round(P.lightness));
  adjList.putObject(cTID("Hst2"), hstMaster);
  if (!P.colorize && P.ranges && P.ranges.length) {
    for (i = 0; i < P.ranges.length; i++) {
      var rg = P.ranges[i], rd = new ActionDescriptor();
      rd.putInteger(cTID("LclR"), rg.local_range);
      rd.putInteger(cTID("BgnR"), rg.begin_ramp);
      rd.putInteger(cTID("BgnS"), rg.begin_sustain);
      rd.putInteger(cTID("EndS"), rg.end_sustain);
      rd.putInteger(cTID("EndR"), rg.end_ramp);
      rd.putInteger(cTID("H   "), Math.round(rg.hue));
      rd.putInteger(cTID("Strt"), Math.round(rg.saturation));
      rd.putInteger(cTID("Lght"), Math.round(rg.lightness));
      adjList.putObject(cTID("Hst2"), rd);
    }
  }
  td.putList(cTID("Adjs"), adjList);
  adjLayer.putObject(cTID("Type"), cTID("HStr"), td);
} else if (at == "color_balance") {
  td = new ActionDescriptor();
  var putTriplet = function (key, arr) {
    var lst = new ActionList(), start = (m == DocumentMode.LAB) ? 1 : 0, k;
    for (k = start; k < 3; k++) lst.putInteger(Math.round(arr[k]));
    td.putList(key, lst);
  };
  putTriplet(cTID("ShdL"), P.shadows);
  putTriplet(cTID("MdtL"), P.midtones);
  putTriplet(cTID("HghL"), P.highlights);
  td.putBoolean(cTID("PrsL"), !!P.preserve_luminosity);
  adjLayer.putObject(cTID("Type"), cTID("ClrB"), td);
} else if (at == "brightness_contrast") {
  td = new ActionDescriptor();
  td.putInteger(cTID("Brgh"), Math.round(P.brightness));
  td.putInteger(cTID("Cntr"), Math.round(P.contrast));
  td.putBoolean(sTID("useLegacy"), !!P.use_legacy);
  adjLayer.putObject(cTID("Type"), cTID("BrgC"), td);
} else if (at == "vibrance") {
  if (P.vibrance === 0 && P.saturation === 0) {
    adjLayer.putClass(cTID("Type"), sTID("vibrance"));
  } else {
    td = new ActionDescriptor();
    td.putInteger(sTID("vibrance"), Math.round(P.vibrance));
    td.putInteger(sTID("saturation"), Math.round(P.saturation));
    adjLayer.putObject(cTID("Type"), sTID("vibrance"), td);
  }
} else if (at == "black_and_white") {
  td = new ActionDescriptor();
  td.putInteger(cTID("Rd  "), Math.round(P.red));
  td.putInteger(cTID("Yllw"), Math.round(P.yellow));
  td.putInteger(cTID("Grn "), Math.round(P.green));
  td.putInteger(cTID("Cyn "), Math.round(P.cyan));
  td.putInteger(cTID("Bl  "), Math.round(P.blue));
  td.putInteger(cTID("Mgnt"), Math.round(P.magenta));
  td.putBoolean(sTID("useTint"), !!P.use_tint);
  if (P.use_tint && P.tint_color) {
    td.putObject(sTID("tintColor"), cTID("RGBC"), __rgbc(P.tint_color[0], P.tint_color[1], P.tint_color[2]));
  }
  adjLayer.putObject(cTID("Type"), cTID("BanW"), td);
} else if (at == "exposure") {
  td = new ActionDescriptor();
  td.putEnumerated(sTID("presetKind"), sTID("presetKindType"), sTID("presetKindCustom"));
  td.putDouble(cTID("Exps"), P.exposure);
  td.putDouble(cTID("Ofst"), P.offset);
  td.putDouble(sTID("gammaCorrection"), P.gamma);
  adjLayer.putObject(cTID("Type"), cTID("Exps"), td);
} else if (at == "gradient_map") {
  td = new ActionDescriptor();
  td.putBoolean(cTID("Dthr"), !!P.dither);
  td.putBoolean(cTID("Rvrs"), !!P.reverse);
  var gd = new ActionDescriptor();
  gd.putString(cTID("Nm  "), P.gradient_name || "Custom");
  gd.putEnumerated(cTID("GrdF"), cTID("GrdF"), cTID("CstS"));
  gd.putDouble(cTID("Intr"), 4096);
  var clrs = new ActionList();
  for (i = 0; i < P.stops.length; i++) {
    var st = P.stops[i], sd = new ActionDescriptor();
    sd.putObject(cTID("Clr "), cTID("RGBC"), __rgbc(st.color[0], st.color[1], st.color[2]));
    sd.putEnumerated(cTID("Type"), cTID("Clry"), cTID("UsrS"));
    sd.putInteger(cTID("Lctn"), Math.round(st.location * 4096 / 100));
    sd.putInteger(cTID("Mdpn"), Math.round(st.midpoint));
    clrs.putObject(cTID("Clrt"), sd);
  }
  gd.putList(cTID("Clrs"), clrs);
  var trns = new ActionList();
  var t0 = new ActionDescriptor();
  t0.putUnitDouble(cTID("Opct"), cTID("#Prc"), 100);
  t0.putInteger(cTID("Lctn"), 0);
  t0.putInteger(cTID("Mdpn"), 50);
  trns.putObject(cTID("TrnS"), t0);
  var t1 = new ActionDescriptor();
  t1.putUnitDouble(cTID("Opct"), cTID("#Prc"), 100);
  t1.putInteger(cTID("Lctn"), 4096);
  t1.putInteger(cTID("Mdpn"), 50);
  trns.putObject(cTID("TrnS"), t1);
  gd.putList(cTID("Trns"), trns);
  td.putObject(cTID("Grad"), cTID("Grdn"), gd);
  adjLayer.putObject(cTID("Type"), cTID("GdMp"), td);
} else if (at == "photo_filter") {
  td = new ActionDescriptor();
  var sc = __rgb(P.color[0], P.color[1], P.color[2]);
  var lc = new ActionDescriptor();
  lc.putDouble(cTID("Lmnc"), sc.lab.l);
  lc.putDouble(cTID("A   "), sc.lab.a);
  lc.putDouble(cTID("B   "), sc.lab.b);
  td.putObject(cTID("Clr "), cTID("LbCl"), lc);
  td.putInteger(sTID("density"), Math.round(P.density));
  td.putBoolean(sTID("preserveLuminosity"), !!P.preserve_luminosity);
  adjLayer.putObject(cTID("Type"), sTID("photoFilter"), td);
} else {
  throw new Error("Unsupported adjustment_type: " + at);
}
desc.putObject(cTID("Usng"), cTID("AdjL"), adjLayer);
executeAction(cTID("Mk  "), desc, DialogModes.NO);
var l = d.activeLayer;
if (ARGS.name) l.name = ARGS.name;
l.opacity = ARGS.opacity;
if (ARGS.clipped) {
  l.grouped = true;
  if (!l.grouped) throw new Error("Failed to create clipping mask on adjustment layer");
}
return { adjustment_type: at, layer: __layerInfo(l, l.name, 0, 0) };
""", {"adjustment_type": adj_norm, "name": name, "clipped": clipped, "opacity": float(opacity),
      "params": clean_params, "layer": layer}, history=True)


@mcp.tool()
async def photoshop_resize_image(
    width: Optional[_NumFloat] = None,
    height: Optional[_NumFloat] = None,
    resolution: Optional[_NumFloat] = None,
    resample: Literal[
        "bicubic_automatic", "automatic", "bicubic", "bicubic_sharper",
        "bicubic_smoother", "bilinear", "nearest_neighbor", "preserve_details", "none",
    ] = "bicubic_automatic",
    constrain_proportions: bool = True,
) -> dict:
    """Đổi kích thước ảnh (Image Size). width/height: pixel (1–300000); resolution: PPI (> 0, <= 24000).
    Khi constrain_proportions=True chỉ truyền width HOẶC height (không truyền cả hai), hoặc đặt constrain_proportions=False.
    Khi resample='none' chỉ đổi resolution (không truyền width/height)."""
    if width is None and height is None and resolution is None:
        return {"success": False, "error": "Specify at least one of width, height, or resolution"}
    if width is not None and (not _is_finite_num(width) or not (1 <= width <= 300000)):
        return {"success": False, "error": "width must be a finite number between 1 and 300000 px"}
    if height is not None and (not _is_finite_num(height) or not (1 <= height <= 300000)):
        return {"success": False, "error": "height must be a finite number between 1 and 300000 px"}
    if resolution is not None and (not _is_finite_num(resolution) or not (0 < resolution <= 24000)):
        return {"success": False, "error": "resolution must be a finite number > 0 and <= 24000"}
    if not isinstance(constrain_proportions, bool):
        return {"success": False, "error": "constrain_proportions must be a boolean"}
    resample_norm = resample.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(resample, str) else ""
    valid_resamples = (
        "bicubic_automatic", "automatic", "bicubic", "bicubic_sharper",
        "bicubic_smoother", "bilinear", "nearest_neighbor", "preserve_details", "none",
    )
    if resample_norm not in valid_resamples:
        return {"success": False, "error": f"Unknown resample method: {resample}"}
    if resample_norm == "none" and (width is not None or height is not None):
        return {"success": False, "error": "Cannot specify width or height when resample='none'; provide only resolution to change PPI without resampling pixels"}
    if constrain_proportions and width is not None and height is not None:
        return {"success": False, "error": "When constrain_proportions=True, specify only width OR height (not both), or set constrain_proportions=False"}
    return await jsx("Đổi kích thước ảnh", r"""
var d = __doc();
var prev = { width: __px(d.width), height: __px(d.height), resolution: d.resolution };
var rmMap = {
  bicubic_automatic: ResampleMethod.BICUBICAUTOMATIC || ResampleMethod.AUTOMATIC,
  automatic: ResampleMethod.AUTOMATIC || ResampleMethod.BICUBICAUTOMATIC,
  bicubic: ResampleMethod.BICUBIC,
  bicubic_sharper: ResampleMethod.BICUBICSHARPER,
  bicubic_smoother: ResampleMethod.BICUBICSMOOTHER,
  bilinear: ResampleMethod.BILINEAR,
  nearest_neighbor: ResampleMethod.NEARESTNEIGHBOR,
  preserve_details: ResampleMethod.PRESERVEDETAILS,
  none: ResampleMethod.NONE
};
var rm = rmMap[ARGS.resample];
if (!rm) throw new Error("Unsupported resample method: " + ARGS.resample);
var w = ARGS.width, h = ARGS.height, res = ARGS.resolution;
if (ARGS.resample == "none") {
  if (w !== null || h !== null) throw new Error("Cannot specify width/height with resample='none'");
  d.resizeImage(null, null, res, rm);
} else {
  if (!ARGS.constrain_proportions && (w !== null || h !== null)) {
    if (w === null) w = prev.width;
    if (h === null) h = prev.height;
  }
  var wUV = w !== null ? UnitValue(w, "px") : null;
  var hUV = h !== null ? UnitValue(h, "px") : null;
  d.resizeImage(wUV, hUV, res, rm);
}
return { document: __docInfo(d), previous: prev };
""", {"width": width, "height": height, "resolution": resolution, "resample": resample_norm,
      "constrain_proportions": constrain_proportions}, history=True)


@mcp.tool()
async def photoshop_resize_canvas(
    width: Optional[_NumFloat] = None,
    height: Optional[_NumFloat] = None,
    anchor: Literal[
        "top_left", "top_center", "top_right",
        "middle_left", "middle_center", "middle_right",
        "bottom_left", "bottom_center", "bottom_right",
    ] = "middle_center",
    relative: bool = False,
    fill_color: Optional[list[_NumFloat]] = None,
) -> dict:
    """Đổi kích thước canvas (Canvas Size) tính bằng pixel; không co giãn nội dung layer.
    relative=True: cộng/trừ delta vào kích thước hiện tại. fill_color: [r, g, b] áp dụng khi mở rộng file có Background layer."""
    if width is None and height is None:
        return {"success": False, "error": "Specify at least one of width or height"}
    if not isinstance(relative, bool):
        return {"success": False, "error": "relative must be a boolean"}
    for param, val in (("width", width), ("height", height)):
        if val is not None:
            if not _is_finite_num(val):
                return {"success": False, "error": f"{param} must be a finite number"}
            if not relative and not (1 <= val <= 300000):
                return {"success": False, "error": f"{param} must be between 1 and 300000 px when relative=False"}
    anchor_norm = anchor.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(anchor, str) else ""
    valid_anchors = (
        "top_left", "top_center", "top_right",
        "middle_left", "middle_center", "middle_right",
        "bottom_left", "bottom_center", "bottom_right",
    )
    if anchor_norm not in valid_anchors:
        return {"success": False, "error": f"Unknown anchor: {anchor}"}
    clean_fill = None
    if fill_color is not None:
        try:
            clean_fill = _validate_rgb_seq(fill_color, "fill_color")
        except ValueError as exc:
            return {"success": False, "error": str(exc)}
    return await jsx("Đổi kích thước canvas", r"""
var d = __doc(), prevW = __px(d.width), prevH = __px(d.height);
var anc = __anchor(ARGS.anchor);
var newW = ARGS.relative ? (prevW + (ARGS.width !== null ? ARGS.width : 0)) : (ARGS.width !== null ? ARGS.width : prevW);
var newH = ARGS.relative ? (prevH + (ARGS.height !== null ? ARGS.height : 0)) : (ARGS.height !== null ? ARGS.height : prevH);
if (newW < 1 || newH < 1) throw new Error("Resulting canvas dimensions must be >= 1 px (got " + newW + "x" + newH + ")");
if (newW > 300000 || newH > 300000) throw new Error("Resulting canvas dimensions exceed 300000 px limit");
var prevBg = null;
try {
  if (ARGS.fill_color !== null) {
    prevBg = app.backgroundColor;
    app.backgroundColor = __rgb(ARGS.fill_color[0], ARGS.fill_color[1], ARGS.fill_color[2]);
  }
  d.resizeCanvas(UnitValue(newW, "px"), UnitValue(newH, "px"), anc);
} finally {
  try { if (prevBg !== null) app.backgroundColor = prevBg; } catch (_) {}
}
return { document: __docInfo(d), previous: { width: prevW, height: prevH } };
""", {"width": width, "height": height, "anchor": anchor_norm, "relative": relative,
      "fill_color": clean_fill}, history=True)


@mcp.tool()
async def photoshop_crop_document(
    left: _NumFloat,
    top: _NumFloat,
    right: _NumFloat,
    bottom: _NumFloat,
    delete_cropped_pixels: bool = True,
    angle: _NumFloat = 0.0,
) -> dict:
    """Cắt (Crop) tài liệu theo khung [left, top, right, bottom] (px).
    delete_cropped_pixels=False giữ lại pixel ngoài vùng cắt (không huỷ dữ liệu ngoài khung)."""
    for param, val in (("left", left), ("top", top), ("right", right), ("bottom", bottom), ("angle", angle)):
        if not _is_finite_num(val):
            return {"success": False, "error": f"{param} must be a finite number"}
    if right <= left or bottom <= top:
        return {"success": False, "error": "Crop bounds require right > left and bottom > top"}
    if (right - left) < 1 or (bottom - top) < 1:
        return {"success": False, "error": "Crop dimensions must be at least 1x1 px"}
    if not isinstance(delete_cropped_pixels, bool):
        return {"success": False, "error": "delete_cropped_pixels must be a boolean"}
    return await jsx("Cắt tài liệu", r"""
var d = __doc(), W = __px(d.width), H = __px(d.height);
if (ARGS.right <= 0 || ARGS.bottom <= 0 || ARGS.left >= W || ARGS.top >= H) {
  throw new Error("Crop bounds do not intersect document canvas (" + W + "x" + H + ")");
}
if (ARGS.delete_cropped_pixels) {
  var bounds = [UnitValue(ARGS.left, "px"), UnitValue(ARGS.top, "px"), UnitValue(ARGS.right, "px"), UnitValue(ARGS.bottom, "px")];
  if (ARGS.angle !== 0) d.crop(bounds, ARGS.angle);
  else d.crop(bounds);
} else {
  var desc = new ActionDescriptor(), rect = new ActionDescriptor();
  rect.putUnitDouble(cTID("Top "), cTID("#Pxl"), ARGS.top);
  rect.putUnitDouble(cTID("Left"), cTID("#Pxl"), ARGS.left);
  rect.putUnitDouble(cTID("Btom"), cTID("#Pxl"), ARGS.bottom);
  rect.putUnitDouble(cTID("Rght"), cTID("#Pxl"), ARGS.right);
  desc.putObject(cTID("T   "), cTID("Rctn"), rect);
  desc.putUnitDouble(cTID("Angl"), cTID("#Ang"), ARGS.angle);
  desc.putBoolean(cTID("Dlt "), false);
  executeAction(cTID("Crop"), desc, DialogModes.NO);
}
if (__px(d.width) < 1 || __px(d.height) < 1) throw new Error("Document is empty after crop");
return { document: __docInfo(d), previous: { width: W, height: H }, delete_cropped_pixels: !!ARGS.delete_cropped_pixels };
""", {"left": left, "top": top, "right": right, "bottom": bottom,
      "delete_cropped_pixels": delete_cropped_pixels, "angle": angle}, history=True)


@mcp.tool()
async def photoshop_trim_document(
    based_on: Literal["transparent", "top_left", "bottom_right"] = "transparent",
    top: bool = True,
    bottom: bool = True,
    left: bool = True,
    right: bool = True,
) -> dict:
    """Cắt gọn viền (Trim) dựa trên pixel trong suốt hoặc màu góc trên-trái / dưới-phải."""
    based_norm = based_on.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(based_on, str) else ""
    if based_norm not in ("transparent", "top_left", "bottom_right"):
        return {"success": False, "error": f"Unknown based_on: {based_on}"}
    for edge_name, edge_val in (("top", top), ("bottom", bottom), ("left", left), ("right", right)):
        if not isinstance(edge_val, bool):
            return {"success": False, "error": f"{edge_name} must be a boolean"}
    if not any((top, bottom, left, right)):
        return {"success": False, "error": "At least one edge (top, bottom, left, right) must be True"}
    return await jsx("Cắt gọn viền", r"""
var d = __doc(), prevW = __px(d.width), prevH = __px(d.height);
var ttMap = { transparent: TrimType.TRANSPARENT, top_left: TrimType.TOPLEFT, bottom_right: TrimType.BOTTOMRIGHT };
var tt = ttMap[ARGS.based_on];
if (!tt) throw new Error("Unknown based_on: " + ARGS.based_on);
if (ARGS.based_on == "transparent" && d.layers.length == 1 && d.layers[0].isBackgroundLayer) {
  throw new Error("Cannot trim transparent pixels when the document only has an opaque Background layer (unlock Background layer or use based_on='top_left' / 'bottom_right')");
}
d.trim(tt, ARGS.top, ARGS.left, ARGS.bottom, ARGS.right);
if (__px(d.width) < 1 || __px(d.height) < 1) throw new Error("Document is empty after trim");
return { document: __docInfo(d), previous: { width: prevW, height: prevH }, trimmed: (__px(d.width) !== prevW || __px(d.height) !== prevH) };
""", {"based_on": based_norm, "top": top, "bottom": bottom, "left": left, "right": right}, history=True)


@mcp.tool()
async def photoshop_flip_rotate(
    target: Literal["canvas", "layer"] = "canvas",
    layer: str = "",
    direction: Optional[Literal["horizontal", "vertical"]] = None,
    angle: Optional[_NumFloat] = None,
) -> dict:
    """Lật (flip) hoặc xoay (rotate) toàn bộ canvas hoặc một layer cụ thể.
    Truyền direction ('horizontal' | 'vertical') HOẶC angle (độ), không truyền cả hai."""
    target_norm = target.strip().lower() if isinstance(target, str) else ""
    if target_norm not in ("canvas", "layer"):
        return {"success": False, "error": f"Unknown target: {target}"}
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    if target_norm == "canvas" and layer.strip():
        return {"success": False, "error": "Do not specify layer when target='canvas'; set target='layer' to flip/rotate a layer"}
    if direction is None and angle is None:
        return {"success": False, "error": "Specify either direction ('horizontal'/'vertical') or angle (degrees)"}
    if direction is not None and angle is not None:
        return {"success": False, "error": "Specify either direction or angle, not both"}
    dir_norm = None
    if direction is not None:
        dir_norm = direction.strip().lower() if isinstance(direction, str) else ""
        if dir_norm not in ("horizontal", "vertical"):
            return {"success": False, "error": f"Unknown direction: {direction}"}
    if angle is not None and not _is_finite_num(angle):
        return {"success": False, "error": "angle must be a finite number"}
    return await jsx("Lật / Xoay", r"""
var d = __doc();
if (ARGS.target == "canvas") {
  if (ARGS.direction !== null) {
    d.flipCanvas(ARGS.direction == "horizontal" ? Direction.HORIZONTAL : Direction.VERTICAL);
  } else if (ARGS.angle !== 0) {
    d.rotateCanvas(ARGS.angle);
  }
  return { target: "canvas", operation: ARGS.direction !== null ? ("flip_" + ARGS.direction) : "rotate", document: __docInfo(d) };
}
var l = __find(d, ARGS.layer);
if (l.isBackgroundLayer) throw new Error("Cannot flip or rotate Background layer (rename or unlock it first)");
if (l.allLocked) throw new Error("Layer is locked: " + l.name);
var b = l.bounds, w = __px(b[2]) - __px(b[0]), h = __px(b[3]) - __px(b[1]);
if (w <= 0 || h <= 0) throw new Error("Layer is empty, cannot flip or rotate");
if (ARGS.direction !== null) {
  if (ARGS.direction == "horizontal") l.resize(-100, 100, AnchorPosition.MIDDLECENTER);
  else l.resize(100, -100, AnchorPosition.MIDDLECENTER);
} else if (ARGS.angle !== 0) {
  l.rotate(ARGS.angle, AnchorPosition.MIDDLECENTER);
}
return { target: "layer", operation: ARGS.direction !== null ? ("flip_" + ARGS.direction) : "rotate", layer: __brief(l) };
""", {"target": target_norm, "layer": layer, "direction": dir_norm, "angle": angle}, history=True)


@mcp.tool()
async def photoshop_list_fonts(query: str = "", limit: _NumInt = 100) -> dict:
    """Liệt kê font đang cài trong Photoshop (chỉ đọc). Trả về postScriptName dùng cho các tool chữ."""
    if not isinstance(query, str) or _has_control_chars(query):
        return {"success": False, "error": "query must be a string without control characters"}
    if not _is_int_value(limit) or not (1 <= limit <= 1000):
        return {"success": False, "error": "limit must be an integer between 1 and 1000"}
    return await jsx("Liệt kê font", r"""
var q = String(ARGS.query || "").toLowerCase(), lim = ARGS.limit;
var fonts = app.fonts, n = fonts.length, seen = {}, out = [], total = 0, matched = 0, i;
for (i = 0; i < n; i++) {
  try {
    var f = fonts[i];
    var nm = String(f.name || ""), psn = String(f.postScriptName || ""), fam = String(f.family || ""), sty = String(f.style || "");
    var key = psn || (nm + "|" + fam + "|" + sty);
    if (seen[key]) continue;
    seen[key] = true;
    total++;
    if (q) {
      var hay = (nm + "\n" + psn + "\n" + fam + " " + sty).toLowerCase();
      if (hay.indexOf(q) === -1) continue;
    }
    matched++;
    if (out.length < lim) out.push({ name: nm, postScriptName: psn, family: fam, style: sty });
  } catch (_) {}
}
return { total_fonts: total, matched: matched, returned: out.length, truncated: matched > out.length, fonts: out };
""", {"query": query, "limit": limit}, history=False)


@mcp.tool()
async def photoshop_update_text_layer(
    layer: str = "",
    text: Optional[str] = None,
    font: Optional[str] = None,
    size: Optional[_NumFloat] = None,
    color_r: Optional[_NumFloat] = None,
    color_g: Optional[_NumFloat] = None,
    color_b: Optional[_NumFloat] = None,
    justification: Optional[Literal[
        "left", "center", "right",
        "left_justified", "center_justified", "right_justified", "fully_justified",
    ]] = None,
    leading: Optional[_NumFloat | str] = None,
    tracking: Optional[_NumFloat] = None,
    faux_bold: Optional[bool] = None,
    faux_italic: Optional[bool] = None,
    anti_alias: Optional[Literal["none", "sharp", "crisp", "strong", "smooth"]] = None,
    position_x: Optional[_NumFloat] = None,
    position_y: Optional[_NumFloat] = None,
) -> dict:
    """Cập nhật nội dung và định dạng layer chữ (font, size px, màu RGB, căn lề, leading px hoặc 'auto',
    tracking, faux_bold, faux_italic, anti_alias, vị trí px). Trả về layer + text_info chi tiết."""
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    if all(v is None for v in (
        text, font, size, color_r, color_g, color_b, justification,
        leading, tracking, faux_bold, faux_italic, anti_alias, position_x, position_y,
    )):
        return {"success": False, "error": "Specify at least one text or formatting property to update"}
    if text is not None and not isinstance(text, str):
        return {"success": False, "error": "text must be a string"}
    if font is not None and (not isinstance(font, str) or not font.strip() or _has_control_chars(font)):
        return {"success": False, "error": "font must be a non-empty string without control characters"}
    if size is not None and (not _is_finite_num(size) or not (0 < size <= 10000)):
        return {"success": False, "error": "size must be a finite number > 0 and <= 10000 px"}
    color_vals = (color_r, color_g, color_b)
    if any(v is not None for v in color_vals):
        if any(v is None for v in color_vals):
            return {"success": False, "error": "Specify all three color_r, color_g, color_b together"}
        rgb_err = _validate_rgb(color_r, color_g, color_b)
        if rgb_err:
            return {"success": False, "error": rgb_err}
    just_norm = None
    if justification is not None:
        just_norm = justification.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(justification, str) else ""
        if just_norm not in ("left", "center", "right", "left_justified", "center_justified", "right_justified", "fully_justified"):
            return {"success": False, "error": f"Unknown justification: {justification}"}
    lead_norm: Optional[float | str] = None
    if leading is not None:
        if isinstance(leading, str):
            if leading.strip().lower() != "auto":
                return {"success": False, "error": "leading string value must be 'auto'"}
            lead_norm = "auto"
        elif _is_finite_num(leading) and 0 < leading <= 10000:
            lead_norm = float(leading)
        else:
            return {"success": False, "error": "leading must be 'auto' or a finite number > 0 and <= 10000 px"}
    if tracking is not None and (not _is_finite_num(tracking) or not (-1000 <= tracking <= 10000)):
        return {"success": False, "error": "tracking must be a finite number between -1000 and 10000"}
    if faux_bold is not None and not isinstance(faux_bold, bool):
        return {"success": False, "error": "faux_bold must be a boolean"}
    if faux_italic is not None and not isinstance(faux_italic, bool):
        return {"success": False, "error": "faux_italic must be a boolean"}
    aa_norm = None
    if anti_alias is not None:
        aa_norm = anti_alias.strip().lower() if isinstance(anti_alias, str) else ""
        if aa_norm not in ("none", "sharp", "crisp", "strong", "smooth"):
            return {"success": False, "error": f"Unknown anti_alias: {anti_alias}"}
    for param, val in (("position_x", position_x), ("position_y", position_y)):
        if val is not None and not _is_finite_num(val):
            return {"success": False, "error": f"{param} must be a finite number"}
    return await jsx("Sửa layer chữ", r"""
var d = __doc(), l = __find(d, ARGS.layer);
if (l.typename == "LayerSet" || l.kind != LayerKind.TEXT) {
  throw new Error("Target layer is not a text layer: " + l.name);
}
var t = l.textItem;
var justMap = {
  left: Justification.LEFT, center: Justification.CENTER, right: Justification.RIGHT,
  left_justified: Justification.LEFTJUSTIFIED, center_justified: Justification.CENTERJUSTIFIED,
  right_justified: Justification.RIGHTJUSTIFIED, fully_justified: Justification.FULLYJUSTIFIED
};
var aaMap = {
  none: AntiAlias.NONE, sharp: AntiAlias.SHARP, crisp: AntiAlias.CRISP,
  strong: AntiAlias.STRONG, smooth: AntiAlias.SMOOTH
};
var jEnum = null;
if (ARGS.justification !== null) {
  jEnum = justMap[ARGS.justification];
  if (!jEnum) throw new Error("Unknown justification: " + ARGS.justification);
  if (t.kind == TextType.POINTTEXT && /_justified$/.test(ARGS.justification)) {
    throw new Error("Justified alignment ('" + ARGS.justification + "') only applies to paragraph text layers; use left, center, or right for point text");
  }
}
var aaEnum = null;
if (ARGS.anti_alias !== null) {
  aaEnum = aaMap[ARGS.anti_alias];
  if (!aaEnum) throw new Error("Unknown anti_alias: " + ARGS.anti_alias);
}
var resolvedFont = ARGS.font !== null ? __resolveFont(ARGS.font) : null;
var prevTU = null;
try {
  prevTU = app.preferences.typeUnits;
  if (prevTU != TypeUnits.POINTS) app.preferences.typeUnits = TypeUnits.POINTS;
  else prevTU = null;
  if (ARGS.text !== null) t.contents = String(ARGS.text).replace(/\r\n|\n/g, "\r");
  if (resolvedFont !== null) t.font = resolvedFont;
  if (ARGS.size !== null) t.size = UnitValue(ARGS.size * 72 / d.resolution, "pt");
  if (ARGS.color_r !== null) t.color = __rgb(ARGS.color_r, ARGS.color_g, ARGS.color_b);
  if (jEnum !== null) t.justification = jEnum;
  if (ARGS.leading === "auto") {
    t.useAutoLeading = true;
  } else if (ARGS.leading !== null) {
    t.useAutoLeading = false;
    t.leading = UnitValue(ARGS.leading * 72 / d.resolution, "pt");
  }
  if (ARGS.tracking !== null) t.tracking = ARGS.tracking;
  if (ARGS.faux_bold !== null) t.fauxBold = ARGS.faux_bold;
  if (ARGS.faux_italic !== null) t.fauxItalic = ARGS.faux_italic;
  if (aaEnum !== null) t.antiAliasMethod = aaEnum;
  if (ARGS.position_x !== null || ARGS.position_y !== null) {
    var curPos = t.position;
    var nx = ARGS.position_x !== null ? ARGS.position_x : __px(curPos[0]);
    var ny = ARGS.position_y !== null ? ARGS.position_y : __px(curPos[1]);
    t.position = [UnitValue(nx, "px"), UnitValue(ny, "px")];
  }
} finally {
  try { if (prevTU !== null) app.preferences.typeUnits = prevTU; } catch (_) {}
}
return { layer: __layerInfo(l, l.name, 0, 0), text_info: __textInfo(l, d) };
""", {"layer": layer, "text": text, "font": font, "size": size,
      "color_r": color_r, "color_g": color_g, "color_b": color_b,
      "justification": just_norm, "leading": lead_norm, "tracking": tracking,
      "faux_bold": faux_bold, "faux_italic": faux_italic, "anti_alias": aa_norm,
      "position_x": position_x, "position_y": position_y}, history=True)


@mcp.tool()
async def photoshop_convert_to_smart_object(layer: str = "", layers: Optional[list[str]] = None) -> dict:
    """Chuyển một layer, một group hoặc danh sách nhiều layer thành Smart Object."""
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    if layers is not None:
        if not isinstance(layers, list) or not layers:
            return {"success": False, "error": "layers must be a non-empty list of layer references"}
        if any(not isinstance(item, str) or not item.strip() or _has_control_chars(item) for item in layers):
            return {"success": False, "error": "layers items must be non-empty strings without control characters"}
        if layer.strip():
            return {"success": False, "error": "Specify either layer or layers, not both"}
    return await jsx("Chuyển thành Smart Object", r"""
var d = __doc(), ids = [];
if (ARGS.layers && ARGS.layers.length) {
  var seen = {}, list = [], i;
  for (i = 0; i < ARGS.layers.length; i++) {
    var item = __find(d, ARGS.layers[i]);
    if (seen[item.id]) throw new Error("Duplicate layer in layers list: " + item.name);
    if (item.allLocked) throw new Error("Layer is locked: " + item.name);
    seen[item.id] = true;
    list.push(item);
    ids.push(item.id);
  }
  for (i = 0; i < list.length; i++) {
    var cur = list[i].parent;
    while (cur && cur != d) {
      if (seen[cur.id]) throw new Error("Cannot combine parent group and descendant layer: " + list[i].name);
      cur = cur.parent;
    }
  }
} else {
  var l = __find(d, ARGS.layer);
  if (l.allLocked) throw new Error("Layer is locked: " + l.name);
  ids.push(l.id);
}
__selectIds(ids);
executeAction(sTID("newPlacedLayer"), new ActionDescriptor(), DialogModes.NO);
var out = d.activeLayer;
return { layer: __layerInfo(out, out.name, 0, 0) };
""", {"layer": layer, "layers": layers}, history=True)


@mcp.tool()
async def photoshop_replace_smart_object(file_path: str, layer: str = "") -> dict:
    """Thay nội dung (Replace Contents) của một Smart Object bằng file ảnh/PSD khác trên máy."""
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    try:
        clean_path = str(_validate_input_file_path(file_path, "file_path"))
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    return await jsx("Thay nội dung Smart Object", r"""
var d = __doc(), l = __find(d, ARGS.layer);
if (l.typename == "LayerSet" || l.kind != LayerKind.SMARTOBJECT) {
  throw new Error("Layer '" + l.name + "' is not a Smart Object");
}
if (l.allLocked) throw new Error("Smart Object layer is locked: " + l.name);
var f = new File(ARGS.file_path);
if (!f.exists) throw new Error("File not found: " + ARGS.file_path);
__selectIds([l.id]);
var desc = new ActionDescriptor();
desc.putPath(cTID("null"), f);
executeAction(sTID("placedLayerReplaceContents"), desc, DialogModes.NO);
var out = d.activeLayer;
return { layer: __layerInfo(out, out.name, 0, 0), file_path: f.fsName };
""", {"layer": layer, "file_path": clean_path}, history=True)


@mcp.tool()
async def photoshop_rasterize_layer(
    layer: str = "",
    target: Literal["entire", "text", "shape", "fill_content", "vector_mask", "layer_style", "linked_layers"] = "entire",
) -> dict:
    """Rasterize layer (biến chữ, vector, shape, Smart Object hoặc layer style thành pixel thường)."""
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    target_norm = target.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(target, str) else ""
    valid_targets = ("entire", "text", "shape", "fill_content", "vector_mask", "layer_style", "linked_layers")
    if target_norm not in valid_targets:
        return {"success": False, "error": f"Unknown target: {target}"}
    return await jsx("Rasterize layer", r"""
var d = __doc(), l = __find(d, ARGS.layer), t = ARGS.target;
if (l.typename == "LayerSet") throw new Error("Cannot rasterize a group (LayerSet); merge it or convert to Smart Object first");
if (l.isBackgroundLayer) throw new Error("Cannot rasterize Background layer");
if (l.allLocked) throw new Error("Layer is locked: " + l.name);
var hasVMask = __getBool(l.id, "hasVectorMask");
var hasStyle = __hasLayerStyle(l.id);
if (t == "entire" && l.kind == LayerKind.NORMAL && !hasVMask && !hasStyle) {
  return { layer: __layerInfo(l, l.name, 0, 0), target: t, already_rasterized: true };
}
if (t == "text" && l.kind != LayerKind.TEXT) throw new Error("Target 'text' requires a Text layer");
if (t == "vector_mask" && !hasVMask) throw new Error("Layer has no vector mask to rasterize");
if (t == "layer_style" && !hasStyle) throw new Error("Layer has no layer style to rasterize");
if (t == "linked_layers") {
  var ll = null;
  try { ll = l.linkedLayers; } catch (_) {}
  if (!ll || !ll.length) throw new Error("Layer '" + l.name + "' has no linked layers");
  var needsRast = (l.kind != LayerKind.NORMAL || hasVMask), li;
  for (li = 0; li < ll.length && !needsRast; li++) {
    var lk = ll[li];
    if (lk.typename != "LayerSet" && (lk.kind != LayerKind.NORMAL || __getBool(lk.id, "hasVectorMask"))) needsRast = true;
  }
  if (!needsRast) return { layer: __layerInfo(l, l.name, 0, 0), target: t, already_rasterized: true };
}
__selectIds([l.id]);
if (t == "layer_style") {
  var desc = new ActionDescriptor(), ref = new ActionReference();
  ref.putIdentifier(cTID("Lyr "), l.id);
  desc.putReference(cTID("null"), ref);
  desc.putEnumerated(sTID("what"), sTID("rasterizeItem"), sTID("layerStyle"));
  executeAction(sTID("rasterizeLayer"), desc, DialogModes.NO);
} else {
  var map = {
    entire: RasterizeType.ENTIRELAYER,
    text: RasterizeType.TEXTCONTENTS,
    shape: RasterizeType.SHAPE,
    fill_content: RasterizeType.FILLCONTENT,
    vector_mask: RasterizeType.LAYERCLIPPINGPATH,
    linked_layers: RasterizeType.LINKEDLAYERS
  };
  if (!map[t]) throw new Error("Unknown rasterize target: " + t);
  l.rasterize(map[t]);
}
var out = d.activeLayer;
return { layer: __layerInfo(out, out.name, 0, 0), target: t, already_rasterized: false };
""", {"layer": layer, "target": target_norm}, history=True)


@mcp.tool()
async def photoshop_merge_layers(
    mode: Literal["merge_down", "merge_visible", "merge_selected", "flatten_image"] = "merge_down",
    layers: Optional[list[str]] = None,
    layer: str = "",
) -> dict:
    """Gộp layer: merge_down (gộp xuống layer ngay dưới), merge_visible (gộp mọi layer đang hiện),
    merge_selected (gộp danh sách `layers` hoặc 1 group), flatten_image (gộp phẳng thành Background)."""
    mode_norm = mode.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(mode, str) else ""
    if mode_norm not in ("merge_down", "merge_visible", "merge_selected", "flatten_image"):
        return {"success": False, "error": f"Unknown mode: {mode}"}
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    if layers is not None:
        if not isinstance(layers, list):
            return {"success": False, "error": "layers must be a list of non-empty layer references"}
        if any(not isinstance(item, str) or not item.strip() or _has_control_chars(item) for item in layers):
            return {"success": False, "error": "layers items must be non-empty strings without control characters"}
    if mode_norm == "merge_selected":
        if not layers:
            return {"success": False, "error": "merge_selected requires layers list"}
        if layer.strip():
            return {"success": False, "error": "Do not combine layer and layers in merge_selected"}
    elif mode_norm == "merge_down":
        if layers is not None:
            if len(layers) > 1:
                return {"success": False, "error": "merge_down accepts at most one layer"}
            if len(layers) == 1 and layer.strip():
                return {"success": False, "error": "Specify either layer or layers for merge_down, not both"}
    else:
        if (layers is not None and len(layers) > 0) or layer.strip():
            return {"success": False, "error": f"{mode_norm} does not take layer or layers"}
    target_ref = layers[0] if (mode_norm == "merge_down" and layers and len(layers) == 1 and not layer.strip()) else layer
    return await jsx("Gộp layer", r"""
var d = __doc(), mode = ARGS.mode, merged = null;
function hasVisibleArt(c) {
  for (var i = 0; i < c.layers.length; i++) {
    var it = c.layers[i];
    if (!it.visible) continue;
    if (it.typename == "LayerSet") { if (hasVisibleArt(it)) return true; }
    else return true;
  }
  return false;
}
if (mode == "merge_down") {
  var l = __find(d, ARGS.target_ref);
  if (l.isBackgroundLayer) throw new Error("Cannot merge down Background layer");
  if (l.typename == "LayerSet") throw new Error("Cannot merge_down a group (LayerSet); use merge_selected to merge a group");
  var sibs = l.parent.layers, idx = -1, i;
  for (i = 0; i < sibs.length; i++) { if (sibs[i].id == l.id) { idx = i; break; } }
  if (idx < 0 || idx >= sibs.length - 1) throw new Error("No layer below '" + l.name + "' to merge down into");
  var below = sibs[idx + 1];
  if (!l.visible) throw new Error("Cannot merge down hidden layer '" + l.name + "'");
  if (!below.visible) throw new Error("Cannot merge down into hidden layer '" + below.name + "'");
  if (below.typename == "LayerSet") throw new Error("Cannot merge down onto a group (LayerSet) '" + below.name + "'");
  if (l.allLocked || below.allLocked) throw new Error("Cannot merge locked layers");
  merged = l.merge();
} else if (mode == "merge_visible") {
  if (!hasVisibleArt(d)) throw new Error("No visible layers to merge");
  d.mergeVisibleLayers();
  merged = d.activeLayer;
} else if (mode == "merge_selected") {
  var seen = {}, list = [], ids = [], j;
  for (j = 0; j < ARGS.layers.length; j++) {
    var item = __find(d, ARGS.layers[j]);
    if (seen[item.id]) throw new Error("Duplicate layer in layers list: " + item.name);
    if (!item.visible) throw new Error("Cannot merge hidden layer '" + item.name + "'");
    if (item.allLocked) throw new Error("Cannot merge locked layer '" + item.name + "'");
    seen[item.id] = true;
    list.push(item);
    ids.push(item.id);
  }
  for (j = 0; j < list.length; j++) {
    var cur = list[j].parent;
    while (cur && cur != d) {
      if (seen[cur.id]) throw new Error("Cannot combine parent group and descendant layer: " + list[j].name);
      cur = cur.parent;
    }
  }
  if (list.length == 1 && list[0].typename != "LayerSet") {
    throw new Error("merge_selected requires at least 2 layers (or 1 group)");
  }
  __selectIds(ids);
  executeAction(cTID("Mrg2"), new ActionDescriptor(), DialogModes.NO);
  merged = d.activeLayer;
} else if (mode == "flatten_image") {
  d.flatten();
  merged = d.activeLayer;
} else {
  throw new Error("Unknown mode: " + mode);
}
return { mode: mode, layer: __layerInfo(merged, merged.name, 0, 0), layer_count: d.layers.length };
""", {"mode": mode_norm, "target_ref": target_ref, "layers": layers or []}, history=True)


@mcp.tool()
async def photoshop_apply_filter(
    layer: str = "",
    filter_type: Literal[
        "gaussian_blur", "motion_blur", "unsharp_mask", "smart_sharpen", "high_pass", "add_noise"
    ] = "gaussian_blur",
    params: Optional[dict[str, Any]] = None,
) -> dict:
    """Áp dụng filter lên layer pixel hoặc Smart Object (Smart Object tự gắn Smart Filter không phá huỷ).
    params theo filter_type:
      - gaussian_blur: {radius: 0.1..1000}
      - motion_blur: {angle: -360..360, distance: 1..2000}
      - unsharp_mask: {amount: 1..500, radius: 0.1..250, threshold: 0..255}
      - smart_sharpen: {amount: 1..500, radius: 0.1..64, noise_reduction: 0..100, remove: 'gaussian_blur'|'lens_blur'|'motion_blur', angle: -360..360}
      - high_pass: {radius: 0.1..1000}
      - add_noise: {amount: 0.1..400, distribution: 'gaussian'|'uniform', monochromatic: bool}"""
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    ft_norm = filter_type.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(filter_type, str) else ""
    if ft_norm not in ("gaussian_blur", "motion_blur", "unsharp_mask", "smart_sharpen", "high_pass", "add_noise"):
        return {"success": False, "error": f"Unknown filter_type: {filter_type}"}
    if params is not None and not isinstance(params, dict):
        return {"success": False, "error": "params must be a dict or null"}
    try:
        clean_params = _validate_filter_params(ft_norm, params or {})
    except ValueError as exc:
        return {"success": False, "error": str(exc)}
    return await jsx("Áp dụng filter", r"""
var d = __doc(), l = __find(d, ARGS.layer), ft = ARGS.filter_type, P = ARGS.params;
if (d.mode == DocumentMode.BITMAP || d.mode == DocumentMode.INDEXEDCOLOR) {
  throw new Error("Filters are not supported in " + __enum(d.mode, "DocumentMode.") + " mode");
}
if (l.typename == "LayerSet") {
  throw new Error("Cannot apply filter to a group (LayerSet); select a pixel or Smart Object layer");
}
if (l.kind != LayerKind.NORMAL && l.kind != LayerKind.SMARTOBJECT) {
  throw new Error("Cannot apply filter to layer kind '" + __enum(l.kind, "LayerKind.") + "' (rasterize or convert to Smart Object first)");
}
if (!l.visible) throw new Error("Cannot apply filter to hidden layer '" + l.name + "'");
if (l.allLocked || l.pixelsLocked) throw new Error("Cannot apply filter to locked layer '" + l.name + "'");
var b = l.bounds;
if (__px(b[2]) <= __px(b[0]) || __px(b[3]) <= __px(b[1])) {
  throw new Error("Layer '" + l.name + "' is empty (no pixels to filter)");
}
var isSmart = (l.kind == LayerKind.SMARTOBJECT);
__selectIds([l.id]);
if (ft == "gaussian_blur") {
  if (P.radius <= 250) l.applyGaussianBlur(P.radius);
  else {
    var gb = new ActionDescriptor();
    gb.putUnitDouble(cTID("Rds "), cTID("#Pxl"), P.radius);
    executeAction(cTID("GsnB"), gb, DialogModes.NO);
  }
} else if (ft == "motion_blur") {
  if (P.distance <= 999) l.applyMotionBlur(P.angle, P.distance);
  else {
    var mb = new ActionDescriptor();
    mb.putInteger(cTID("Angl"), P.angle);
    mb.putUnitDouble(cTID("Dstn"), cTID("#Pxl"), P.distance);
    executeAction(cTID("MtnB"), mb, DialogModes.NO);
  }
} else if (ft == "unsharp_mask") {
  l.applyUnSharpMask(P.amount, P.radius, P.threshold);
} else if (ft == "smart_sharpen") {
  var ss = new ActionDescriptor();
  ss.putEnumerated(sTID("presetKind"), sTID("presetKindType"), sTID("presetKindCustom"));
  ss.putBoolean(sTID("useLegacy"), false);
  ss.putUnitDouble(cTID("Amnt"), cTID("#Prc"), P.amount);
  ss.putUnitDouble(cTID("Rds "), cTID("#Pxl"), P.radius);
  ss.putUnitDouble(sTID("noiseReduction"), cTID("#Prc"), P.noise_reduction);
  var rm = P.remove == "gaussian_blur" ? cTID("GsnB") : (P.remove == "motion_blur" ? cTID("MtnB") : sTID("lensBlur"));
  ss.putEnumerated(cTID("blur"), sTID("blurType"), rm);
  if (P.remove == "motion_blur") ss.putInteger(cTID("Angl"), P.angle);
  executeAction(sTID("smartSharpen"), ss, DialogModes.NO);
} else if (ft == "high_pass") {
  l.applyHighPass(P.radius);
} else if (ft == "add_noise") {
  var dist = (P.distribution == "uniform") ? NoiseDistribution.UNIFORM : NoiseDistribution.GAUSSIAN;
  l.applyAddNoise(P.amount, dist, !!P.monochromatic);
} else {
  throw new Error("Unknown filter_type: " + ft);
}
return { filter_type: ft, is_smart_filter: isSmart, layer: __layerInfo(l, l.name, 0, 0) };
""", {"layer": layer, "filter_type": ft_norm, "params": clean_params}, history=True)


# ---------------------------------------------------------------- F2.11 color sampling, histogram, history & layer details

@mcp.tool()
async def photoshop_sample_color(x: Optional[_NumFloat] = None, y: Optional[_NumFloat] = None,
                                 region: Optional[list[_NumFloat]] = None) -> dict:
    """Lấy mẫu màu tại điểm (x, y) hoặc trung bình trong vùng [left, top, right, bottom] (px) mà không làm bẩn file."""
    has_xy = x is not None or y is not None
    has_reg = region is not None
    if has_xy and has_reg:
        return {"success": False, "error": "Specify either (x, y) or region, not both"}
    if not has_xy and not has_reg:
        return {"success": False, "error": "Specify either (x, y) or region"}
    if has_xy:
        if x is None or y is None:
            return {"success": False, "error": "Both x and y are required for point sampling"}
        if not _is_finite_num(x) or not _is_finite_num(y) or x < 0 or y < 0:
            return {"success": False, "error": "x and y must be finite numbers >= 0"}
        args = {"mode": "point", "x": float(x), "y": float(y)}
    else:
        if not isinstance(region, (list, tuple)) or len(region) != 4:
            return {"success": False, "error": "region must be [left, top, right, bottom]"}
        if not all(_is_finite_num(v) for v in region) or region[2] <= region[0] or region[3] <= region[1]:
            return {"success": False, "error": "region must have 4 finite numbers with right > left and bottom > top"}
        args = {"mode": "region", "region": [float(v) for v in region]}
    return await jsx("Lấy mẫu màu", r"""
var d = __doc(), W = __px(d.width), H = __px(d.height);
var modeStr = __enum(d.mode, "DocumentMode.");
var bpc = __BITS[String(d.bitsPerChannel).replace("BitsPerChannelType.", "")] || null;
if (ARGS.mode == "point") {
  if (ARGS.x < 0 || ARGS.y < 0 || ARGS.x >= W || ARGS.y >= H) {
    throw new Error("Point (" + ARGS.x + ", " + ARGS.y + ") is outside document bounds (" + W + "x" + H + ")");
  }
  var prevRU = app.preferences.rulerUnits;
  if (prevRU != Units.PIXELS) app.preferences.rulerUnits = Units.PIXELS; else prevRU = null;
  var sampler = null, tmpDoc = null;
  try {
    tmpDoc = d.duplicate("mcp_sample_tmp", true);
    app.activeDocument = tmpDoc;
    if (tmpDoc.mode == DocumentMode.BITMAP) tmpDoc.changeMode(ChangeMode.GRAYSCALE);
    try { tmpDoc.colorSamplers.removeAll(); } catch (_) {}
    sampler = tmpDoc.colorSamplers.add([UnitValue(ARGS.x, "px"), UnitValue(ARGS.y, "px")]);
    var sc = null, isTrans = false;
    try {
      sc = sampler.color;
      if (!sc || sc.model == ColorModel.NONE) isTrans = true;
    } catch (ce) {
      var cmsg = String(ce && ce.message ? ce.message : ce);
      if (/modal|busy|cancel|bận/i.test(cmsg)) throw ce;
      isTrans = true;
    }
    if (isTrans) {
      return {
        sample_type: "point",
        point: { x: ARGS.x, y: ARGS.y },
        mode: modeStr,
        bit_depth: bpc,
        transparent: true,
        model: null,
        hex: null,
        rgb: null,
        hsb: null,
        cmyk: null,
        lab: null,
        gray: null
      };
    }
    var obj = __solidColorObj(sc);
    obj.sample_type = "point";
    obj.point = { x: ARGS.x, y: ARGS.y };
    obj.mode = modeStr;
    obj.bit_depth = bpc;
    obj.transparent = false;
    return obj;
  } finally {
    if (sampler) { try { sampler.remove(); } catch (_) {} }
    if (tmpDoc) { try { tmpDoc.close(SaveOptions.DONOTSAVECHANGES); } catch (_) {} try { app.activeDocument = d; } catch (_) {} }
    try { if (prevRU !== null) app.preferences.rulerUnits = prevRU; } catch (_) {}
  }
}
var r = ARGS.region;
var L = Math.max(0, r[0]), T = Math.max(0, r[1]), R = Math.min(W, r[2]), B = Math.min(H, r[3]);
if (R <= L || B <= T) throw new Error("region is outside document bounds (" + W + "x" + H + ")");
var c = d.duplicate("mcp_sample_tmp", true);
app.activeDocument = c;
try {
  if (c.mode == DocumentMode.BITMAP) c.changeMode(ChangeMode.GRAYSCALE);
  if (c.mode == DocumentMode.INDEXEDCOLOR || c.mode == DocumentMode.MULTICHANNEL) c.changeMode(ChangeMode.RGB);
  if (c.bitsPerChannel == BitsPerChannelType.THIRTYTWO) c.bitsPerChannel = BitsPerChannelType.SIXTEEN;
  c.selection.select([[L, T], [R, T], [R, B], [L, B]], SelectionType.REPLACE, 0, false);
  var chans = (c.componentChannels && c.componentChannels.length) ? c.componentChannels : c.channels;
  var raw = [], ci;
  for (ci = 0; ci < chans.length; ci++) raw.push(__chanMean(chans[ci]));
  var rsc = new SolidColor();
  if (c.mode == DocumentMode.GRAYSCALE || c.mode == DocumentMode.DUOTONE || raw.length == 1) {
    rsc.gray.gray = Math.max(0, Math.min(100, (255 - (raw.length ? raw[0] : 0)) * 100 / 255));
  } else if (c.mode == DocumentMode.CMYK && raw.length >= 4) {
    rsc.cmyk.cyan = Math.max(0, Math.min(100, (255 - raw[0]) * 100 / 255));
    rsc.cmyk.magenta = Math.max(0, Math.min(100, (255 - raw[1]) * 100 / 255));
    rsc.cmyk.yellow = Math.max(0, Math.min(100, (255 - raw[2]) * 100 / 255));
    rsc.cmyk.black = Math.max(0, Math.min(100, (255 - raw[3]) * 100 / 255));
  } else if (c.mode == DocumentMode.LAB && raw.length >= 3) {
    var lv = Math.max(0, Math.min(100, raw[0] * 100 / 255));
    var av = Math.max(-128, Math.min(127, raw[1] - 128));
    var bv = Math.max(-128, Math.min(127, raw[2] - 128));
    try { rsc.lab.l = lv; rsc.lab.a = av; rsc.lab.b = bv; } catch (_) {}
    try { if (rsc.lab.L !== undefined) { rsc.lab.L = lv; rsc.lab.A = av; rsc.lab.B = bv; } } catch (_) {}
  } else {
    rsc.rgb.red = Math.max(0, Math.min(255, raw[0] || 0));
    rsc.rgb.green = Math.max(0, Math.min(255, raw[1] || 0));
    rsc.rgb.blue = Math.max(0, Math.min(255, raw[2] || 0));
  }
  var robj = __solidColorObj(rsc);
  robj.sample_type = "region";
  robj.region = { left: L, top: T, right: R, bottom: B };
  robj.mode = modeStr;
  robj.bit_depth = bpc;
  robj.transparent = false;
  return robj;
} finally {
  try { c.close(SaveOptions.DONOTSAVECHANGES); } finally { try { app.activeDocument = d; } catch (_) {} }
}
""", args, history=False)


@mcp.tool()
async def photoshop_get_histogram(channel: str = "composite", include_bins: bool = False,
                                  bins_count: _NumInt = 256) -> dict:
    """Thống kê biểu đồ sáng (histogram) toàn ảnh hoặc theo vùng chọn: min, max, mean, median, std_dev, clipping."""
    if not isinstance(channel, str) or not channel.strip() or _has_control_chars(channel):
        return {"success": False, "error": "channel must be a non-empty string without control characters"}
    if not isinstance(include_bins, bool):
        return {"success": False, "error": "include_bins must be a boolean"}
    if not _is_int_value(bins_count) or not (1 <= bins_count <= 256):
        return {"success": False, "error": "bins_count must be an integer between 1 and 256"}
    return await jsx("Đọc histogram", r"""
var d = __doc();
if (d.mode == DocumentMode.BITMAP) throw new Error("Histogram is not supported in bitmap mode");
if (d.bitsPerChannel == BitsPerChannelType.THIRTYTWO) throw new Error("Histogram is not supported in 32-bit HDR mode; convert to 8-bit or 16-bit first");
var hasSel = false;
try { d.selection.bounds; hasSel = true; } catch (_) {}
var chRaw = String(ARGS.channel), chLow = chRaw.toLowerCase();
var h = null, resolvedChannel = null, channelKind = null, i;
if (chLow == "composite" || chLow == "master") {
  if (d.mode == DocumentMode.MULTICHANNEL) throw new Error("Composite histogram is not supported in multichannel mode; specify a channel name");
  if (d.mode == DocumentMode.RGB || d.mode == DocumentMode.CMYK || d.mode == DocumentMode.INDEXEDCOLOR) {
    h = d.histogram;
    resolvedChannel = "composite";
    channelKind = "composite";
  } else if (d.mode == DocumentMode.GRAYSCALE || d.mode == DocumentMode.DUOTONE) {
    h = d.componentChannels[0].histogram;
    resolvedChannel = d.componentChannels[0].name;
    channelKind = "component";
  } else if (d.mode == DocumentMode.LAB) {
    try {
      h = d.histogram;
      resolvedChannel = "composite";
      channelKind = "composite";
    } catch (_) {
      h = d.componentChannels[0].histogram;
      resolvedChannel = d.componentChannels[0].name;
      channelKind = "component";
    }
  } else {
    h = d.componentChannels[0].histogram;
    resolvedChannel = d.componentChannels[0].name;
    channelKind = "component";
  }
} else {
  var targetCh = null;
  for (i = 0; i < d.channels.length; i++) {
    if (String(d.channels[i].name).toLowerCase() == chLow) { targetCh = d.channels[i]; break; }
  }
  if (!targetCh) {
    var compIdx = -1;
    if (d.mode == DocumentMode.RGB) {
      if (chLow == "red") compIdx = 0; else if (chLow == "green") compIdx = 1; else if (chLow == "blue") compIdx = 2;
    } else if (d.mode == DocumentMode.CMYK) {
      if (chLow == "cyan") compIdx = 0; else if (chLow == "magenta") compIdx = 1; else if (chLow == "yellow") compIdx = 2; else if (chLow == "black") compIdx = 3;
    } else if (d.mode == DocumentMode.LAB) {
      if (chLow == "lightness" || chLow == "l") compIdx = 0; else if (chLow == "a") compIdx = 1; else if (chLow == "b") compIdx = 2;
    } else if (d.mode == DocumentMode.GRAYSCALE || d.mode == DocumentMode.DUOTONE) {
      if (chLow == "gray" || chLow == "black") compIdx = 0;
    }
    if (compIdx >= 0 && d.componentChannels && compIdx < d.componentChannels.length) {
      targetCh = d.componentChannels[compIdx];
    } else if (/^\d+$/.test(chLow)) {
      var cidx = Number(chLow);
      if (cidx >= 0 && cidx < d.channels.length) targetCh = d.channels[cidx];
    }
  }
  if (!targetCh) {
    var avail = [];
    for (i = 0; i < d.channels.length; i++) avail.push(d.channels[i].name);
    throw new Error("Channel not found: " + chRaw + " (available: " + avail.join(", ") + ")");
  }
  h = targetCh.histogram;
  resolvedChannel = targetCh.name;
  channelKind = (targetCh.kind == ChannelType.COMPONENT) ? "component" : "alpha";
}
var count = 0, sum = 0, minV = null, maxV = null;
for (i = 0; i < h.length; i++) {
  var c = h[i];
  if (c > 0) {
    if (minV === null) minV = i;
    maxV = i;
    count += c;
    sum += i * c;
  }
}
var res = {
  mode: __enum(d.mode, "DocumentMode."),
  channel: resolvedChannel,
  channel_kind: channelKind,
  has_selection: hasSel,
  pixel_count: count,
  min: minV,
  max: maxV,
  mean: null,
  median: null,
  std_dev: null,
  shadow_clip_percent: null,
  highlight_clip_percent: null
};
if (count > 0) {
  var meanVal = sum / count;
  var sqSum = 0;
  for (i = 0; i < h.length; i++) {
    if (h[i] > 0) {
      var diff = i - meanVal;
      sqSum += h[i] * diff * diff;
    }
  }
  var half = count / 2, cum = 0, m1 = null, m2 = null;
  for (i = 0; i < h.length; i++) {
    cum += h[i];
    if (m1 === null && cum >= half) m1 = i;
    if (m2 === null && cum > half) { m2 = i; break; }
  }
  if (m2 === null) m2 = m1;
  var med = (m1 + m2) / 2;
  res.mean = __round2(meanVal);
  res.median = __round2(med);
  res.std_dev = __round2(Math.sqrt(sqSum / count));
  res.shadow_clip_percent = Math.round((h[0] / count) * 10000) / 100;
  res.highlight_clip_percent = Math.round((h[255] / count) * 10000) / 100;
}
if (ARGS.include_bins) {
  var K = ARGS.bins_count, outBins = [], b;
  for (i = 0; i < K; i++) outBins.push(0);
  for (i = 0; i < h.length; i++) {
    b = Math.min(K - 1, Math.floor(i * K / 256));
    outBins[b] += h[i];
  }
  res.bin_count = K;
  res.bins = outBins;
}
return res;
""", {"channel": channel.strip(), "include_bins": include_bins, "bins_count": bins_count}, history=False)


@mcp.tool()
async def photoshop_get_history(limit: _NumInt = 100) -> dict:
    """Liệt kê các bước lịch sử (History States) và trạng thái đang chọn hiện tại của file đang mở."""
    if not _is_int_value(limit) or not (1 <= limit <= 1000):
        return {"success": False, "error": "limit must be an integer between 1 and 1000"}
    return await jsx("Đọc lịch sử", r"""
var d = __doc(), h = d.historyStates, total = h.length, activeIdx = -1, activeName = null, i;
var cur = null;
try { cur = d.activeHistoryState; } catch (_) {}
for (i = 0; i < total; i++) {
  if (cur && h[i] == cur) { activeIdx = i; activeName = String(h[i].name); break; }
}
var start = Math.max(0, total - ARGS.limit), states = [];
for (i = start; i < total; i++) {
  states.push({
    index: i,
    name: String(h[i].name),
    snapshot: !!h[i].snapshot,
    is_active: (i === activeIdx)
  });
}
return {
  document: d.name,
  total: total,
  active_index: activeIdx,
  active_name: activeName,
  can_undo: (activeIdx > 0),
  can_redo: (activeIdx >= 0 && activeIdx < total - 1),
  returned: states.length,
  truncated: (start > 0),
  states: states
};
""", {"limit": limit}, history=False)


@mcp.tool()
async def photoshop_get_layer_details(layer: str = "") -> dict:
    """Thông tin chi tiết của một layer/group: khoá, mask, layer styles, Smart Object, Smart Filters, text, fill/adjustment."""
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    return await jsx("Chi tiết layer", r"""
var d = __doc(), l = __find(d, ARGS.layer);
return { layer: __layerDetails(l, d) };
""", {"layer": layer}, history=False)


# ---------------------------------------------------------------- F2.12 selection refine, fill, styles, shapes, align, guides & export layer

@mcp.tool()
async def photoshop_modify_selection(
    operation: Literal["expand", "contract", "feather", "smooth", "border"],
    radius: _NumIntOrFloat,
) -> dict:
    """Tinh chỉnh vùng chọn hiện tại: expand/contract/feather/smooth/border theo bán kính/độ rộng pixel."""
    op = operation.strip().lower() if isinstance(operation, str) else ""
    if op not in ("expand", "contract", "feather", "smooth", "border"):
        return {"success": False, "error": f"Unknown operation: {operation}"}
    if not _is_finite_num(radius):
        return {"success": False, "error": "radius must be a finite number"}
    if op in ("expand", "contract") and not (0 < radius <= 500):
        return {"success": False, "error": f"radius for {op} must be > 0 and <= 500"}
    if op == "feather" and not (0 < radius <= 1000):
        return {"success": False, "error": "radius for feather must be > 0 and <= 1000"}
    if op == "smooth" and (not _is_int_value(radius) or not (1 <= radius <= 500)):
        return {"success": False, "error": "radius for smooth must be an integer between 1 and 500"}
    if op == "border" and not (1 <= radius <= 200):
        return {"success": False, "error": "radius for border must be between 1 and 200"}
    return await jsx("Tinh chỉnh vùng chọn", r"""
var d = __doc(), op = ARGS.operation, r = ARGS.radius;
var hasSel = false;
try { d.selection.bounds; hasSel = true; } catch (_) {}
if (!hasSel) throw new Error("No active selection");
if (op == "expand") d.selection.expand(UnitValue(r, "px"));
else if (op == "contract") d.selection.contract(UnitValue(r, "px"));
else if (op == "feather") d.selection.feather(UnitValue(r, "px"));
else if (op == "smooth") d.selection.smooth(Math.round(r));
else if (op == "border") d.selection.selectBorder(UnitValue(r, "px"));
var sb = null;
try {
  sb = d.selection.bounds;
} catch (e) {
  var msg = String(e && e.message ? e.message : e);
  var num = (e && typeof e.number === "number") ? e.number : null;
  if (/modal|busy|cancel|bận/i.test(msg) || num === 9 || num === 8007) throw e;
  if (num === 8800 || /no selection|no pixels|no such element|selection.*not.*available|not currently available|empty/i.test(msg)) {
    return { operation: op, radius: r, has_selection: false };
  }
  throw e;
}
return {
  operation: op,
  radius: r,
  has_selection: true,
  bounds: {
    left: __px(sb[0]), top: __px(sb[1]), right: __px(sb[2]), bottom: __px(sb[3]),
    width: __px(sb[2]) - __px(sb[0]), height: __px(sb[3]) - __px(sb[1])
  }
};
""", {"operation": op, "radius": float(radius) if op != "smooth" else int(radius)}, history=True)


@mcp.tool()
async def photoshop_select_subject(sample_all_layers: bool = False) -> dict:
    """Tự động tạo vùng chọn quanh chủ thể chính (Select Subject). sample_all_layers=True xét toàn bộ layer đang hiện."""
    if not isinstance(sample_all_layers, bool):
        return {"success": False, "error": "sample_all_layers must be a boolean"}
    return await jsx("Chọn chủ thể", r"""
var d = __doc();
if (d.mode == DocumentMode.BITMAP || d.mode == DocumentMode.INDEXEDCOLOR) {
  throw new Error("Select Subject is not supported in " + __enum(d.mode, "DocumentMode.") + " mode");
}
if (!ARGS.sample_all_layers) {
  var al = d.activeLayer;
  if (al.typename == "LayerSet") throw new Error("Select Subject with sample_all_layers=false requires an active pixel/art layer, not a group");
  if (!al.visible) throw new Error("Active layer is hidden: " + al.name);
}
try { d.selection.deselect(); } catch (_) {}
var desc = new ActionDescriptor();
desc.putBoolean(sTID("sampleAllLayers"), !!ARGS.sample_all_layers);
try {
  executeAction(sTID("autoCutout"), desc, DialogModes.NO);
} catch (e) {
  var msg = String(e && e.message ? e.message : e);
  var num = (e && typeof e.number === "number") ? e.number : null;
  if (/modal|busy|cancel|bận/i.test(msg) || num === 9 || num === 8007) throw e;
  if (num === 8800 || /no pixels|no subject|could not find|empty/i.test(msg)) {
    return { has_selection: false, sample_all_layers: !!ARGS.sample_all_layers };
  }
  throw e;
}
var sb = null;
try {
  sb = d.selection.bounds;
} catch (e2) {
  var msg2 = String(e2 && e2.message ? e2.message : e2);
  var num2 = (e2 && typeof e2.number === "number") ? e2.number : null;
  if (/modal|busy|cancel|bận/i.test(msg2) || num2 === 9 || num2 === 8007) throw e2;
  if (num2 === 8800 || /no selection|no pixels|no such element|selection.*not.*available|not currently available|empty/i.test(msg2)) {
    return { has_selection: false, sample_all_layers: !!ARGS.sample_all_layers };
  }
  throw e2;
}
return {
  has_selection: true,
  sample_all_layers: !!ARGS.sample_all_layers,
  bounds: {
    left: __px(sb[0]), top: __px(sb[1]), right: __px(sb[2]), bottom: __px(sb[3]),
    width: __px(sb[2]) - __px(sb[0]), height: __px(sb[3]) - __px(sb[1])
  }
};
""", {"sample_all_layers": sample_all_layers}, history=True, timeout=max(TIMEOUT, 300))


@mcp.tool()
async def photoshop_fill_selection(
    mode: Literal["foreground", "background", "color", "content_aware", "pattern"] = "foreground",
    color_r: Optional[_NumFloat] = None,
    color_g: Optional[_NumFloat] = None,
    color_b: Optional[_NumFloat] = None,
    opacity: _NumFloat = 100,
    blend_mode: str = "normal",
    preserve_transparency: bool = False,
    pattern_name: str = "",
) -> dict:
    """Tô vùng chọn hiện tại (foreground / background / color / content_aware / pattern)."""
    m_norm = mode.strip().lower() if isinstance(mode, str) else ""
    if m_norm not in ("foreground", "background", "color", "content_aware", "pattern"):
        return {"success": False, "error": f"Unknown mode: {mode}"}
    has_any_rgb = any(v is not None for v in (color_r, color_g, color_b))
    if m_norm == "color":
        if any(v is None for v in (color_r, color_g, color_b)):
            return {"success": False, "error": "color_r, color_g, and color_b are all required when mode='color'"}
        rgb_err = _validate_rgb(color_r, color_g, color_b)
        if rgb_err:
            return {"success": False, "error": rgb_err}
    elif has_any_rgb:
        return {"success": False, "error": "color_r/color_g/color_b are only valid when mode='color'"}
    if not isinstance(pattern_name, str) or _has_control_chars(pattern_name):
        return {"success": False, "error": "pattern_name must be a string without control characters"}
    if m_norm == "pattern" and not pattern_name.strip():
        return {"success": False, "error": "pattern_name is required when mode='pattern'"}
    if not _is_finite_num(opacity) or not (1 <= opacity <= 100):
        return {"success": False, "error": "opacity must be a finite number between 1 and 100"}
    try:
        bm_norm = _normalize_blend_mode(blend_mode, allow_fill_only=True)
    except ValueError as error:
        return {"success": False, "error": str(error)}
    if not isinstance(preserve_transparency, bool):
        return {"success": False, "error": "preserve_transparency must be a boolean"}
    return await jsx("Tô vùng chọn", r"""
var d = __doc(), m = ARGS.mode;
if (d.mode == DocumentMode.BITMAP || d.mode == DocumentMode.INDEXEDCOLOR) {
  throw new Error("Fill selection is not supported in " + __enum(d.mode, "DocumentMode.") + " mode");
}
var sb = null;
try { sb = d.selection.bounds; } catch (_) {}
if (!sb) throw new Error("No active selection");
var l = d.activeLayer;
if (l.typename == "LayerSet") throw new Error("Cannot fill a group layer directly; select a pixel layer");
if (l.kind != LayerKind.NORMAL) throw new Error("Cannot fill non-pixel layer '" + l.name + "' (kind: " + __enum(l.kind, "LayerKind.") + ")");
if (!l.visible) throw new Error("Active layer is hidden: " + l.name);
if (l.allLocked || l.pixelsLocked) throw new Error("Active layer is locked: " + l.name);
var desc = new ActionDescriptor();
if (m == "foreground") {
  desc.putEnumerated(cTID("Usng"), cTID("FlCn"), cTID("FrgC"));
} else if (m == "background") {
  desc.putEnumerated(cTID("Usng"), cTID("FlCn"), cTID("BckC"));
} else if (m == "color") {
  desc.putEnumerated(cTID("Usng"), cTID("FlCn"), cTID("Clr "));
  desc.putObject(cTID("Clr "), cTID("RGBC"), __rgbc(ARGS.r, ARGS.g, ARGS.b));
} else if (m == "content_aware") {
  desc.putEnumerated(cTID("Usng"), cTID("FlCn"), sTID("contentAware"));
} else if (m == "pattern") {
  desc.putEnumerated(cTID("Usng"), cTID("FlCn"), cTID("Ptrn"));
  var pd = new ActionDescriptor();
  pd.putString(cTID("Nm  "), ARGS.pattern_name);
  desc.putObject(cTID("Ptrn"), cTID("Ptrn"), pd);
}
desc.putUnitDouble(cTID("Opct"), cTID("#Prc"), ARGS.opacity);
desc.putEnumerated(cTID("Md  "), cTID("BlnM"), __amBlendMode(ARGS.blend_mode, true));
if (ARGS.preserve_transparency) desc.putBoolean(cTID("PrsT"), true);
executeAction(cTID("Fl  "), desc, DialogModes.NO);
return {
  filled: true,
  mode: m,
  layer: __brief(l),
  selection_bounds: { left: __px(sb[0]), top: __px(sb[1]), right: __px(sb[2]), bottom: __px(sb[3]) }
};
""", {
        "mode": m_norm,
        "r": float(color_r) if color_r is not None else 0.0,
        "g": float(color_g) if color_g is not None else 0.0,
        "b": float(color_b) if color_b is not None else 0.0,
        "opacity": float(opacity),
        "blend_mode": bm_norm,
        "preserve_transparency": preserve_transparency,
        "pattern_name": pattern_name.strip(),
    }, history=True)


@mcp.tool()
async def photoshop_set_layer_style(
    layer: str = "",
    style_type: Literal[
        "drop_shadow",
        "stroke",
        "outer_glow",
        "inner_glow",
        "color_overlay",
        "gradient_overlay",
        "clear_styles",
    ] = "drop_shadow",
    params: Optional[dict[str, Any]] = None,
    replace: bool = False,
) -> dict:
    """Thêm/cập nhật hoặc xoá hiệu ứng Layer Style (drop_shadow, stroke, outer_glow, inner_glow, color_overlay, gradient_overlay, clear_styles)."""
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    st_norm = style_type.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(style_type, str) else ""
    if st_norm not in (
        "drop_shadow", "stroke", "outer_glow", "inner_glow",
        "color_overlay", "gradient_overlay", "clear_styles",
    ):
        return {"success": False, "error": f"Unknown style_type: {style_type}"}
    if params is not None and not isinstance(params, dict):
        return {"success": False, "error": "params must be a dict or null"}
    if not isinstance(replace, bool):
        return {"success": False, "error": "replace must be a boolean"}
    try:
        clean_params = _validate_layer_style_params(st_norm, params or {})
    except ValueError as error:
        return {"success": False, "error": str(error)}
    return await jsx("Đặt Layer Style", r"""
var d = __doc(), l = __find(d, ARGS.layer), st = ARGS.style_type, P = ARGS.params;
if (l.isBackgroundLayer) throw new Error("Cannot apply layer styles to Background layer (unlock or rename it first)");
if (l.allLocked) throw new Error("Layer is locked: " + l.name);
__selectIds([l.id]);
if (st == "clear_styles") {
  if (__hasLayerStyle(l.id)) {
    var cd = new ActionDescriptor(), cr = new ActionReference();
    cr.putEnumerated(cTID("Lyr "), cTID("Ordn"), cTID("Trgt"));
    cd.putReference(cTID("null"), cr);
    executeAction(sTID("clearStyle"), cd, DialogModes.NO);
  }
  return { layer: __brief(l), style_type: st, has_layer_style: __hasLayerStyle(l.id) };
}
var lefx = null;
if (!ARGS.replace) {
  var wrap = __getLayerDescProp(l.id, cTID("Lefx"));
  if (wrap) lefx = wrap.getObjectValue(cTID("Lefx"));
}
if (!lefx) {
  lefx = new ActionDescriptor();
  lefx.putUnitDouble(cTID("Scl "), cTID("#Prc"), 100);
}
lefx.putBoolean(sTID("masterFXSwitch"), true);
var fx = new ActionDescriptor();
fx.putBoolean(cTID("enab"), !!P.enabled);
fx.putEnumerated(cTID("Md  "), cTID("BlnM"), __amBlendMode(P.blend_mode, false));
fx.putUnitDouble(cTID("Opct"), cTID("#Prc"), P.opacity);
if (st == "drop_shadow") {
  fx.putObject(cTID("Clr "), cTID("RGBC"), __rgbc(P.color[0], P.color[1], P.color[2]));
  fx.putBoolean(cTID("uglg"), !!P.use_global_light);
  fx.putUnitDouble(cTID("lagl"), cTID("#Ang"), P.angle);
  fx.putUnitDouble(cTID("Dstn"), cTID("#Pxl"), P.distance);
  fx.putUnitDouble(cTID("Ckmt"), cTID("#Pxl"), P.spread);
  fx.putUnitDouble(cTID("blur"), cTID("#Pxl"), P.size);
  fx.putUnitDouble(cTID("Nose"), cTID("#Prc"), 0);
  fx.putBoolean(cTID("AntA"), false);
  lefx.putObject(cTID("DrSh"), cTID("DrSh"), fx);
} else if (st == "stroke") {
  var posMap = { outside: "OutF", inside: "InsF", center: "CtrF" };
  fx.putEnumerated(cTID("Styl"), cTID("FStl"), cTID(posMap[P.position]));
  fx.putEnumerated(cTID("PntT"), cTID("FrFl"), cTID("SClr"));
  fx.putUnitDouble(cTID("Sz  "), cTID("#Pxl"), P.size);
  fx.putObject(cTID("Clr "), cTID("RGBC"), __rgbc(P.color[0], P.color[1], P.color[2]));
  lefx.putObject(cTID("FrFX"), cTID("FrFX"), fx);
} else if (st == "outer_glow") {
  fx.putObject(cTID("Clr "), cTID("RGBC"), __rgbc(P.color[0], P.color[1], P.color[2]));
  fx.putEnumerated(cTID("GlwT"), cTID("BETE"), cTID(P.technique == "precise" ? "PrBL" : "SfBL"));
  fx.putUnitDouble(cTID("Ckmt"), cTID("#Pxl"), P.spread);
  fx.putUnitDouble(cTID("blur"), cTID("#Pxl"), P.size);
  fx.putUnitDouble(cTID("ShdN"), cTID("#Prc"), 0);
  fx.putUnitDouble(cTID("Inpr"), cTID("#Prc"), 50);
  lefx.putObject(cTID("OrGl"), cTID("OrGl"), fx);
} else if (st == "inner_glow") {
  fx.putObject(cTID("Clr "), cTID("RGBC"), __rgbc(P.color[0], P.color[1], P.color[2]));
  fx.putEnumerated(cTID("GlwT"), cTID("BETE"), cTID(P.technique == "precise" ? "PrBL" : "SfBL"));
  fx.putEnumerated(cTID("glwS"), cTID("IGSr"), cTID(P.source == "center" ? "SrcC" : "SrcE"));
  fx.putUnitDouble(cTID("Ckmt"), cTID("#Pxl"), P.choke);
  fx.putUnitDouble(cTID("blur"), cTID("#Pxl"), P.size);
  fx.putUnitDouble(cTID("ShdN"), cTID("#Prc"), 0);
  fx.putUnitDouble(cTID("Inpr"), cTID("#Prc"), 50);
  lefx.putObject(cTID("IrGl"), cTID("IrGl"), fx);
} else if (st == "color_overlay") {
  fx.putObject(cTID("Clr "), cTID("RGBC"), __rgbc(P.color[0], P.color[1], P.color[2]));
  lefx.putObject(cTID("SoFi"), cTID("SoFi"), fx);
} else if (st == "gradient_overlay") {
  var gsMap = { linear: "Lnr ", radial: "Rdl ", angle: "Angl", reflected: "Rflc", diamond: "Dmnd" };
  var grd = new ActionDescriptor();
  grd.putString(cTID("Nm  "), "Custom");
  grd.putEnumerated(cTID("GrdF"), cTID("GrdF"), cTID("CstS"));
  grd.putDouble(cTID("Intr"), 4096);
  var clrs = new ActionList(), trns = new ActionList(), i;
  for (i = 0; i < P.stops.length; i++) {
    var stp = P.stops[i], cs = new ActionDescriptor();
    cs.putObject(cTID("Clr "), cTID("RGBC"), __rgbc(stp.color[0], stp.color[1], stp.color[2]));
    cs.putEnumerated(cTID("Type"), cTID("Clry"), cTID("UsrS"));
    cs.putInteger(cTID("Lctn"), Math.round(stp.location * 40.96));
    cs.putInteger(cTID("Mdpn"), stp.midpoint);
    clrs.putObject(cTID("Clrt"), cs);
  }
  var t0 = new ActionDescriptor(); t0.putUnitDouble(cTID("Opct"), cTID("#Prc"), 100); t0.putInteger(cTID("Lctn"), 0); t0.putInteger(cTID("Mdpn"), 50); trns.putObject(cTID("TrnS"), t0);
  var t1 = new ActionDescriptor(); t1.putUnitDouble(cTID("Opct"), cTID("#Prc"), 100); t1.putInteger(cTID("Lctn"), 4096); t1.putInteger(cTID("Mdpn"), 50); trns.putObject(cTID("TrnS"), t1);
  grd.putList(cTID("Clrs"), clrs);
  grd.putList(cTID("Trns"), trns);
  fx.putObject(cTID("Grad"), cTID("Grdn"), grd);
  fx.putEnumerated(cTID("Type"), cTID("GrdT"), cTID(gsMap[P.style]));
  fx.putUnitDouble(cTID("Angl"), cTID("#Ang"), P.angle);
  fx.putUnitDouble(cTID("Scl "), cTID("#Prc"), P.scale);
  fx.putBoolean(cTID("Rvrs"), !!P.reverse);
  fx.putBoolean(cTID("Dthr"), !!P.dither);
  fx.putBoolean(cTID("Algn"), !!P.align_with_layer);
  lefx.putObject(cTID("GrFl"), cTID("GrFl"), fx);
}
var setDesc = new ActionDescriptor(), setRef = new ActionReference();
setRef.putProperty(cTID("Prpr"), cTID("Lefx"));
setRef.putEnumerated(cTID("Lyr "), cTID("Ordn"), cTID("Trgt"));
setDesc.putReference(cTID("null"), setRef);
setDesc.putObject(cTID("T   "), cTID("Lefx"), lefx);
executeAction(cTID("setd"), setDesc, DialogModes.NO);
return { layer: __brief(l), style_type: st, has_layer_style: __hasLayerStyle(l.id) };
""", {"layer": layer, "style_type": st_norm, "params": clean_params, "replace": replace}, history=True)


@mcp.tool()
async def photoshop_create_shape_layer(
    shape_type: Literal["rectangle", "rounded_rectangle", "ellipse", "line", "polygon"] = "rectangle",
    bounds: Optional[list[_NumFloat]] = None,
    corner_radius: _NumFloat = 10.0,
    sides: _NumInt = 5,
    fill_color: Optional[list[_NumFloat]] = None,
    stroke_color: Optional[list[_NumFloat]] = None,
    stroke_width: _NumFloat = 0.0,
    stroke_alignment: Literal["inside", "center", "outside"] = "center",
    name: str = "",
) -> dict:
    """Tạo Shape Layer (rectangle, rounded_rectangle, ellipse, line, polygon) theo toạ độ pixel [left, top, right, bottom]."""
    st_norm = shape_type.strip().lower() if isinstance(shape_type, str) else ""
    if st_norm not in ("rectangle", "rounded_rectangle", "ellipse", "line", "polygon"):
        return {"success": False, "error": f"Unknown shape_type: {shape_type}"}
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        return {"success": False, "error": "bounds must be [left, top, right, bottom] (or [x1, y1, x2, y2] for line)"}
    if not all(_is_finite_num(v) for v in bounds):
        return {"success": False, "error": "bounds coordinates must be finite numbers"}
    b_list = [float(v) for v in bounds]
    if st_norm == "line":
        if b_list[0] == b_list[2] and b_list[1] == b_list[3]:
            return {"success": False, "error": "line bounds must have non-zero length"}
    else:
        if b_list[2] <= b_list[0] or b_list[3] <= b_list[1]:
            return {"success": False, "error": "bounds must satisfy right > left and bottom > top"}
    if not _is_finite_num(corner_radius) or corner_radius < 0:
        return {"success": False, "error": "corner_radius must be a finite number >= 0"}
    if not _is_int_value(sides) or not (3 <= sides <= 100):
        return {"success": False, "error": "sides must be an integer between 3 and 100"}
    if not _is_finite_num(stroke_width) or stroke_width < 0:
        return {"success": False, "error": "stroke_width must be a finite number >= 0"}
    sa_norm = stroke_alignment.strip().lower() if isinstance(stroke_alignment, str) else ""
    if sa_norm not in ("inside", "center", "outside"):
        return {"success": False, "error": f"Unknown stroke_alignment: {stroke_alignment}"}
    if not isinstance(name, str) or _has_control_chars(name):
        return {"success": False, "error": "name must be a string without control characters"}
    try:
        eff_fill = _validate_rgb_seq(fill_color, "fill_color") if fill_color is not None else None
        eff_stroke = _validate_rgb_seq(stroke_color, "stroke_color") if stroke_color is not None else None
    except ValueError as error:
        return {"success": False, "error": str(error)}
    if eff_stroke is not None and stroke_width == 0:
        return {"success": False, "error": "stroke_width must be > 0 when stroke_color is specified"}
    if stroke_width > 0 and eff_stroke is None:
        eff_stroke = [0.0, 0.0, 0.0]
    fill_enabled = True
    if eff_fill is None:
        if stroke_width > 0:
            fill_enabled = False
            eff_fill = [0.0, 0.0, 0.0]
        else:
            eff_fill = [0.0, 0.0, 0.0]
    return await jsx("Tạo Shape Layer", r"""
var d = __doc(), st = ARGS.shape_type, b = ARGS.bounds;
if (d.mode == DocumentMode.BITMAP || d.mode == DocumentMode.INDEXEDCOLOR) {
  throw new Error("Shape layers are not supported in " + __enum(d.mode, "DocumentMode.") + " mode");
}
var desc = new ActionDescriptor(), ref = new ActionReference();
ref.putClass(sTID("contentLayer"));
desc.putReference(cTID("null"), ref);
var ld = new ActionDescriptor();
if (ARGS.name) ld.putString(cTID("Nm  "), ARGS.name);
var sc = new ActionDescriptor();
sc.putObject(cTID("Clr "), cTID("RGBC"), __rgbc(ARGS.fill_color[0], ARGS.fill_color[1], ARGS.fill_color[2]));
ld.putObject(cTID("Type"), sTID("solidColorLayer"), sc);
var shp = new ActionDescriptor();
if (st == "rectangle" || st == "rounded_rectangle") {
  shp.putUnitDouble(cTID("Top "), cTID("#Pxl"), b[1]);
  shp.putUnitDouble(cTID("Left"), cTID("#Pxl"), b[0]);
  shp.putUnitDouble(cTID("Btom"), cTID("#Pxl"), b[3]);
  shp.putUnitDouble(cTID("Rght"), cTID("#Pxl"), b[2]);
  if (st == "rounded_rectangle" && ARGS.corner_radius > 0) {
    shp.putUnitDouble(sTID("topLeft"), cTID("#Pxl"), ARGS.corner_radius);
    shp.putUnitDouble(sTID("topRight"), cTID("#Pxl"), ARGS.corner_radius);
    shp.putUnitDouble(sTID("bottomLeft"), cTID("#Pxl"), ARGS.corner_radius);
    shp.putUnitDouble(sTID("bottomRight"), cTID("#Pxl"), ARGS.corner_radius);
  }
  ld.putObject(cTID("Shp "), cTID("Rctn"), shp);
} else if (st == "ellipse") {
  shp.putUnitDouble(cTID("Top "), cTID("#Pxl"), b[1]);
  shp.putUnitDouble(cTID("Left"), cTID("#Pxl"), b[0]);
  shp.putUnitDouble(cTID("Btom"), cTID("#Pxl"), b[3]);
  shp.putUnitDouble(cTID("Rght"), cTID("#Pxl"), b[2]);
  ld.putObject(cTID("Shp "), cTID("Elps"), shp);
} else if (st == "line") {
  var p1 = new ActionDescriptor();
  p1.putUnitDouble(cTID("Hrzn"), cTID("#Pxl"), b[0]);
  p1.putUnitDouble(cTID("Vrtc"), cTID("#Pxl"), b[1]);
  var p2 = new ActionDescriptor();
  p2.putUnitDouble(cTID("Hrzn"), cTID("#Pxl"), b[2]);
  p2.putUnitDouble(cTID("Vrtc"), cTID("#Pxl"), b[3]);
  shp.putObject(cTID("Strt"), cTID("Pnt "), p1);
  shp.putObject(cTID("End "), cTID("Pnt "), p2);
  shp.putUnitDouble(cTID("Wdth"), cTID("#Pxl"), Math.max(1, ARGS.stroke_width || 1));
  ld.putObject(cTID("Shp "), sTID("lineClass"), shp);
} else if (st == "polygon") {
  function fpt(x, y) {
    var pt = new ActionDescriptor();
    pt.putDouble(cTID("Hrzn"), x);
    pt.putDouble(cTID("Vrtc"), y);
    return pt;
  }
  var bbox = new ActionDescriptor();
  bbox.putDouble(cTID("Top "), b[1]);
  bbox.putDouble(cTID("Left"), b[0]);
  bbox.putDouble(cTID("Btom"), b[3]);
  bbox.putDouble(cTID("Rght"), b[2]);
  var corners = new ActionDescriptor();
  corners.putObject(sTID("rectangleCornerA"), sTID("point"), fpt(b[0], b[1]));
  corners.putObject(sTID("rectangleCornerB"), sTID("point"), fpt(b[2], b[1]));
  corners.putObject(sTID("rectangleCornerC"), sTID("point"), fpt(b[2], b[3]));
  corners.putObject(sTID("rectangleCornerD"), sTID("point"), fpt(b[0], b[3]));
  shp.putInteger(sTID("sides"), ARGS.sides);
  shp.putInteger(sTID("keyOriginType"), 8);
  shp.putInteger(sTID("keyOriginPolySides"), ARGS.sides);
  shp.putObject(sTID("keyOriginShapeBBox"), sTID("classFloatRect"), bbox);
  shp.putObject(sTID("keyOriginBoxCorners"), sTID("null"), corners);
  shp.putObject(sTID("keyOriginPolyPreviousTightBoxCorners"), sTID("null"), corners);
  shp.putObject(sTID("keyOriginPolyTrueRectCorners"), sTID("null"), corners);
  shp.putDouble(sTID("keyOriginPolyPixelHSF"), 1);
  ld.putObject(cTID("Shp "), sTID("polygon"), shp);
}
var sAlignMap = {
  inside: "strokeStyleAlignInside",
  center: "strokeStyleAlignCenter",
  outside: "strokeStyleAlignOutside"
};
var ss = new ActionDescriptor();
ss.putInteger(sTID("strokeStyleVersion"), 2);
ss.putBoolean(sTID("strokeEnabled"), ARGS.stroke_width > 0);
ss.putBoolean(sTID("fillEnabled"), !!ARGS.fill_enabled);
ss.putUnitDouble(sTID("strokeStyleLineWidth"), cTID("#Pxl"), ARGS.stroke_width);
ss.putUnitDouble(sTID("strokeStyleLineDashOffset"), cTID("#Pxl"), 0);
ss.putDouble(sTID("strokeStyleMiterLimit"), 100);
ss.putEnumerated(sTID("strokeStyleLineCapType"), sTID("strokeStyleLineCapType"), sTID("strokeStyleButtCap"));
ss.putEnumerated(sTID("strokeStyleLineJoinType"), sTID("strokeStyleLineJoinType"), sTID("strokeStyleMiterJoin"));
ss.putEnumerated(sTID("strokeStyleLineAlignment"), sTID("strokeStyleLineAlignment"), sTID(sAlignMap[ARGS.stroke_alignment]));
ss.putBoolean(sTID("strokeStyleScaleLock"), false);
ss.putBoolean(sTID("strokeStyleStrokeAdjust"), false);
ss.putEnumerated(sTID("strokeStyleBlendMode"), cTID("BlnM"), cTID("Nrml"));
ss.putUnitDouble(sTID("strokeStyleOpacity"), cTID("#Prc"), 100);
var sContent = new ActionDescriptor();
var sCol = ARGS.stroke_color || [0, 0, 0];
sContent.putObject(cTID("Clr "), cTID("RGBC"), __rgbc(sCol[0], sCol[1], sCol[2]));
ss.putObject(sTID("strokeStyleContent"), sTID("solidColorLayer"), sContent);
ld.putObject(sTID("strokeStyle"), sTID("strokeStyle"), ss);
desc.putObject(cTID("Usng"), sTID("contentLayer"), ld);
executeAction(cTID("Mk  "), desc, DialogModes.NO);
if (ARGS.name) d.activeLayer.name = ARGS.name; return { shape_type: st, layer: __brief(d.activeLayer) };
""", {
        "shape_type": st_norm,
        "bounds": b_list,
        "corner_radius": float(corner_radius),
        "sides": int(sides),
        "fill_color": eff_fill,
        "fill_enabled": fill_enabled,
        "stroke_color": eff_stroke,
        "stroke_width": float(stroke_width),
        "stroke_alignment": sa_norm,
        "name": name.strip(),
    }, history=True)


@mcp.tool()
async def photoshop_align_layers(
    layers: Optional[list[str]] = None,
    align: Optional[Literal["left", "center_h", "right", "top", "center_v", "bottom"]] = None,
    distribute: Literal["none", "horizontal", "vertical"] = "none",
    align_to: Literal["selection", "canvas"] = "selection",
) -> dict:
    """Căn chỉnh (align) và/hoặc phân bố đều (distribute) các layer theo vùng chọn, canvas hoặc với nhau."""
    al_norm = align.strip().lower() if isinstance(align, str) else None
    if align is not None and al_norm not in ("left", "center_h", "right", "top", "center_v", "bottom"):
        return {"success": False, "error": f"Unknown align: {align}"}
    dist_norm = distribute.strip().lower() if isinstance(distribute, str) else ""
    if dist_norm not in ("none", "horizontal", "vertical"):
        return {"success": False, "error": f"Unknown distribute: {distribute}"}
    at_norm = align_to.strip().lower() if isinstance(align_to, str) else ""
    if at_norm not in ("selection", "canvas"):
        return {"success": False, "error": f"Unknown align_to: {align_to}"}
    if al_norm is None and dist_norm == "none":
        return {"success": False, "error": "Specify align and/or distribute != 'none'"}
    clean_layers: Optional[list[str]] = None
    if layers is not None:
        if not isinstance(layers, (list, tuple)) or not layers:
            return {"success": False, "error": "layers must be a non-empty list of layer IDs, names, or paths"}
        seen: set[str] = set()
        clean_layers = []
        for idx, item in enumerate(layers):
            if not isinstance(item, str) or not item.strip() or _has_control_chars(item):
                return {"success": False, "error": f"layers[{idx}] must be a non-empty string without control characters"}
            s = item.strip()
            if s in seen:
                return {"success": False, "error": f"Duplicate layer reference: {s}"}
            seen.add(s)
            clean_layers.append(s)
    return await jsx("Căn chỉnh layer", r"""
var d = __doc(), ids = [], seen = {}, resolved = [], i;
if (ARGS.layers) {
  for (i = 0; i < ARGS.layers.length; i++) {
    var fl = __find(d, ARGS.layers[i]);
    if (!seen[fl.id]) { seen[fl.id] = 1; ids.push(fl.id); resolved.push(fl); }
  }
} else {
  var tids = __targetLayerIds(d);
  for (i = 0; i < tids.length; i++) {
    if (!seen[tids[i]]) {
      seen[tids[i]] = 1;
      ids.push(tids[i]);
      resolved.push(__find(d, String(tids[i])));
    }
  }
}
if (!ids.length) throw new Error("No target layers found");
for (i = 0; i < resolved.length; i++) {
  var rl = resolved[i];
  if (rl.isBackgroundLayer) throw new Error("Cannot align Background layer (unlock or rename it first)");
  if (rl.allLocked || rl.positionLocked) throw new Error("Layer is locked: " + rl.name);
  var rb = rl.bounds;
  if (__px(rb[2]) <= __px(rb[0]) || __px(rb[3]) <= __px(rb[1])) throw new Error("Layer is empty: " + rl.name);
}
if (ARGS.distribute != "none" && ids.length < 3) {
  throw new Error("Distribute requires at least 3 layers");
}
var hasSel = false;
try { d.selection.bounds; hasSel = true; } catch (_) {}
if (ARGS.align && ids.length < 2 && ARGS.align_to != "canvas" && !hasSel) {
  throw new Error("Align requires at least 2 layers (or an active selection / align_to='canvas')");
}
__selectIds(ids);
var prevCh = null, usedCanvas = (ARGS.align_to == "canvas");
try {
  if (usedCanvas) {
    if (hasSel) {
      prevCh = d.channels.add();
      d.selection.store(prevCh, SelectionType.REPLACE);
    }
    d.selection.selectAll();
  }
  if (ARGS.align) {
    var alignMap = {
      left: "ADSLefts",
      center_h: "ADSCentersH",
      right: "ADSRights",
      top: "ADSTops",
      center_v: "ADSCentersV",
      bottom: "ADSBottoms"
    };
    var ad = new ActionDescriptor(), ar = new ActionReference();
    ar.putEnumerated(cTID("Lyr "), cTID("Ordn"), cTID("Trgt"));
    ad.putReference(cTID("null"), ar);
    ad.putEnumerated(cTID("Usng"), cTID("ADSt"), sTID(alignMap[ARGS.align]));
    ad.putBoolean(sTID("alignToCanvas"), usedCanvas);
    executeAction(cTID("Algn"), ad, DialogModes.NO);
  }
  if (ARGS.distribute != "none") {
    var distMap = { horizontal: "ADSDistH", vertical: "ADSDistV" };
    var dd = new ActionDescriptor(), dr = new ActionReference();
    dr.putEnumerated(cTID("Lyr "), cTID("Ordn"), cTID("Trgt"));
    dd.putReference(cTID("null"), dr);
    dd.putEnumerated(cTID("Usng"), cTID("ADSt"), sTID(distMap[ARGS.distribute]));
    executeAction(cTID("Dstr"), dd, DialogModes.NO);
  }
} finally {
  if (usedCanvas) {
    if (prevCh) {
      try { d.selection.load(prevCh, SelectionType.REPLACE); } catch (_) {}
      try { prevCh.remove(); } catch (_) {}
      try { d.activeChannels = d.componentChannels; } catch (_) {}
    } else {
      try { d.selection.deselect(); } catch (_) {}
    }
  }
}
var outLayers = [];
for (i = 0; i < resolved.length; i++) outLayers.push(__brief(resolved[i]));
return {
  aligned_count: ids.length,
  align: ARGS.align,
  distribute: ARGS.distribute,
  align_to: ARGS.align_to,
  layers: outLayers
};
""", {"layers": clean_layers, "align": al_norm, "distribute": dist_norm, "align_to": at_norm}, history=True)


@mcp.tool()
async def photoshop_manage_guides(
    action: Literal["list", "add", "remove", "clear_all"] = "list",
    orientation: Optional[Literal["horizontal", "vertical"]] = None,
    position: Optional[_NumFloat] = None,
    index: Optional[_NumInt] = None,
) -> dict:
    """Quản lý đường gióng (Guides): list, add, remove (theo index hoặc orientation+position), clear_all."""
    act = action.strip().lower() if isinstance(action, str) else ""
    if act not in ("list", "add", "remove", "clear_all"):
        return {"success": False, "error": f"Unknown action: {action}"}
    ori = orientation.strip().lower() if isinstance(orientation, str) else None
    if orientation is not None and ori not in ("horizontal", "vertical"):
        return {"success": False, "error": f"Unknown orientation: {orientation}"}
    if position is not None and (not _is_finite_num(position) or position < 0):
        return {"success": False, "error": "position must be a finite number >= 0"}
    if index is not None and (not _is_int_value(index) or index < 0):
        return {"success": False, "error": "index must be an integer >= 0"}
    if act in ("list", "clear_all"):
        if orientation is not None or position is not None or index is not None:
            return {"success": False, "error": f"action='{act}' does not accept orientation, position, or index"}
    elif act == "add":
        if ori is None or position is None:
            return {"success": False, "error": "action='add' requires orientation and position"}
        if index is not None:
            return {"success": False, "error": "action='add' does not accept index"}
    elif act == "remove":
        has_idx = index is not None
        has_ori = ori is not None
        has_pos = position is not None
        if has_idx and (has_ori or has_pos):
            return {"success": False, "error": "Specify either index OR (orientation + position), not both"}
        if not has_idx and not (has_ori and has_pos):
            return {"success": False, "error": "action='remove' requires index OR both orientation and position"}
    return await jsx("Quản lý Guides", r"""
var d = __doc(), act = ARGS.action, i;
function listGuides() {
  var arr = [], gi;
  for (gi = 0; gi < d.guides.length; gi++) {
    var gd = d.guides[gi];
    arr.push({
      index: gi,
      orientation: (gd.direction == Direction.HORIZONTAL) ? "horizontal" : "vertical",
      position: __px(gd.coordinate)
    });
  }
  return arr;
}
if (act == "list") {
  var gl = listGuides();
  return { action: "list", count: gl.length, guides: gl };
}
if (act == "add") {
  var dir = (ARGS.orientation == "horizontal") ? Direction.HORIZONTAL : Direction.VERTICAL;
  var added = d.guides.add(dir, UnitValue(ARGS.position, "px"));
  return {
    action: "add",
    guide: {
      index: d.guides.length - 1,
      orientation: ARGS.orientation,
      position: __px(added.coordinate)
    },
    count: d.guides.length
  };
}
if (act == "remove") {
  if (ARGS.index !== null) {
    if (ARGS.index < 0 || ARGS.index >= d.guides.length) {
      throw new Error("Guide index out of range: " + ARGS.index + " (count: " + d.guides.length + ")");
    }
    var rg = d.guides[ARGS.index];
    var remInfo = {
      index: ARGS.index,
      orientation: (rg.direction == Direction.HORIZONTAL) ? "horizontal" : "vertical",
      position: __px(rg.coordinate)
    };
    rg.remove();
    return { action: "remove", removed: remInfo, count: d.guides.length };
  }
  var targetDir = (ARGS.orientation == "horizontal") ? Direction.HORIZONTAL : Direction.VERTICAL;
  var foundIdx = -1;
  for (i = 0; i < d.guides.length; i++) {
    if (d.guides[i].direction == targetDir && Math.abs(__px(d.guides[i].coordinate) - ARGS.position) <= 0.5) {
      foundIdx = i;
      break;
    }
  }
  if (foundIdx < 0) throw new Error("No " + ARGS.orientation + " guide found near " + ARGS.position + " px");
  var remPos = __px(d.guides[foundIdx].coordinate);
  d.guides[foundIdx].remove();
  return {
    action: "remove",
    removed: { index: foundIdx, orientation: ARGS.orientation, position: remPos },
    count: d.guides.length
  };
}
var prevCount = d.guides.length;
try {
  d.guides.removeAll();
} catch (_) {
  while (d.guides.length > 0) d.guides[d.guides.length - 1].remove();
}
return { action: "clear_all", removed_count: prevCount, count: d.guides.length };
""", {
        "action": act,
        "orientation": ori,
        "position": float(position) if position is not None else None,
        "index": index,
    }, history=(act != "list"))


@mcp.tool()
async def photoshop_export_layer(
    file_path: str,
    layer: str = "",
    format: Literal["jpg", "png", "webp"] = "png",
    quality: Optional[_NumInt] = None,
    max_size: _NumInt = 0,
    trim_transparent: bool = True,
    lossless: bool = False,
) -> dict:
    """Xuất riêng một layer hoặc group ra file ảnh (png/jpg/webp) mà không làm đổi file PSD đang mở."""
    if not isinstance(layer, str) or _has_control_chars(layer):
        return {"success": False, "error": "layer must be a string without control characters"}
    fmt = format.strip().lower() if isinstance(format, str) else ""
    if fmt == "jpeg":
        fmt = "jpg"
    if fmt not in ("jpg", "png", "webp"):
        return {"success": False, "error": f"Unknown format: {format} (expected jpg, png, or webp)"}
    try:
        eff_quality = _resolve_output_quality(fmt, quality, lossless)
    except ValueError as error:
        return {"success": False, "error": str(error)}
    if not _is_int_value(max_size) or max_size < 0:
        return {"success": False, "error": "max_size must be an integer >= 0"}
    if not isinstance(trim_transparent, bool):
        return {"success": False, "error": "trim_transparent must be a boolean"}
    try:
        norm_path = str(_prepare_output_path(file_path, fmt))
    except (OSError, ValueError) as error:
        return {"success": False, "error": str(error)}
    output_before = _output_file_snapshot(norm_path)
    return _verify_output_file(await jsx("Xuất layer", r"""
var src = __doc(), l = __find(src, ARGS.layer), fmt = String(ARGS.format).toLowerCase();
var isGroup = (l.typename == "LayerSet");
if (isGroup) {
  var descAll = __all(l, [], ""), visChild = false, di;
  for (di = 0; di < descAll.length; di++) {
    if (descAll[di].l.typename != "LayerSet" && descAll[di].l.visible) { visChild = true; break; }
  }
  if (!visChild) throw new Error("Group '" + l.name + "' has no visible layers to export");
} else {
  var lKind = __enum(l.kind, "LayerKind.");
  var adjOnly = {
    levels: 1, curves: 1, colorbalance: 1, brightnesscontrast: 1, huesaturation: 1,
    selectivecolor: 1, channelmixer: 1, gradientmap: 1, inversion: 1, threshold: 1,
    posterize: 1, photofilter: 1, exposure: 1, blackandwhite: 1, vibrance: 1, colorlookup: 1
  };
  if (adjOnly.hasOwnProperty(lKind)) throw new Error("Cannot export adjustment layer alone: " + l.name);
}
var lb = l.bounds;
if (__px(lb[2]) <= __px(lb[0]) || __px(lb[3]) <= __px(lb[1])) {
  throw new Error("Layer is empty: " + l.name);
}
var tmp = null;
try {
  if (src.mode == DocumentMode.BITMAP || src.mode == DocumentMode.INDEXEDCOLOR) {
    tmp = src.duplicate("mcp_layer_exp_tmp", true);
    app.activeDocument = tmp;
  } else {
    var targetMode = NewDocumentMode.RGB;
    if (src.mode == DocumentMode.CMYK) targetMode = NewDocumentMode.CMYK;
    else if (src.mode == DocumentMode.GRAYSCALE) targetMode = NewDocumentMode.GRAYSCALE;
    else if (src.mode == DocumentMode.LAB) targetMode = NewDocumentMode.LAB;
    tmp = app.documents.add(src.width, src.height, src.resolution, "mcp_layer_exp_tmp", targetMode, DocumentFill.TRANSPARENT, 1.0, src.bitsPerChannel);
    app.activeDocument = src;
    var initLayer = tmp.activeLayer;
    var dup = l.duplicate(tmp, ElementPlacement.PLACEATBEGINNING);
    app.activeDocument = tmp;
    try { if (dup.grouped) dup.grouped = false; } catch (_) {}
    try { if (!dup.visible) dup.visible = true; } catch (_) {}
    try { initLayer.remove(); } catch (_) {}
  }
  if (ARGS.trim) tmp.trim(TrimType.TRANSPARENT);
  var w = __px(tmp.width), h = __px(tmp.height);
  if (w <= 0 || h <= 0) throw new Error("Layer is empty after trimming transparent pixels");
  var m = ARGS.max_size;
  if (m > 0 && Math.max(w, h) > m) {
    var s = m / Math.max(w, h);
    tmp.resizeImage(UnitValue(Math.max(1, Math.round(w * s)), "px"), UnitValue(Math.max(1, Math.round(h * s)), "px"), null, ResampleMethod.BICUBIC);
  }
  if (tmp.mode == DocumentMode.BITMAP) tmp.changeMode(ChangeMode.GRAYSCALE);
  if (tmp.mode != DocumentMode.RGB && tmp.mode != DocumentMode.GRAYSCALE) tmp.changeMode(ChangeMode.RGB);
  var f = new File(ARGS.file_path), o;
  if (fmt == "webp") {
    if (tmp.mode != DocumentMode.RGB) tmp.changeMode(ChangeMode.RGB);
    if (tmp.bitsPerChannel != BitsPerChannelType.EIGHT) tmp.bitsPerChannel = BitsPerChannelType.EIGHT;
    __saveWebP(f, ARGS.quality, ARGS.lossless);
  } else if (fmt == "png") {
    if (tmp.bitsPerChannel != BitsPerChannelType.EIGHT) tmp.bitsPerChannel = BitsPerChannelType.EIGHT;
    o = new PNGSaveOptions();
    tmp.saveAs(f, o, true, Extension.LOWERCASE);
  } else {
    var prevBg = null;
    try {
      prevBg = app.backgroundColor;
      app.backgroundColor = __rgb(255, 255, 255);
      tmp.flatten();
    } finally {
      try { if (prevBg !== null) app.backgroundColor = prevBg; } catch (_) {}
    }
    if (tmp.bitsPerChannel != BitsPerChannelType.EIGHT) tmp.bitsPerChannel = BitsPerChannelType.EIGHT;
    o = new JPEGSaveOptions(); o.quality = ARGS.quality; o.embedColorProfile = true;
    tmp.saveAs(f, o, true, Extension.LOWERCASE);
  }
  var out = { file_path: f.fsName, format: fmt, layer: l.name, width: __px(tmp.width), height: __px(tmp.height) };
} finally {
  if (tmp) try { tmp.close(SaveOptions.DONOTSAVECHANGES); } finally { try { app.activeDocument = src; } catch (_) {} }
  else { try { app.activeDocument = src; } catch (_) {} }
}
return out;
""", {
        "layer": layer,
        "file_path": norm_path,
        "format": fmt,
        "quality": eff_quality,
        "max_size": max_size,
        "trim": trim_transparent,
        "lossless": lossless,
    }, history=False, timeout=max(TIMEOUT, 300)), output_before)


# UXP is opt-in until host validation; COM remains the default backend.
if os.environ.get("PS_UXP_ENABLED") == "1":
    from uxp_tools import register_uxp_tools
    register_uxp_tools(mcp)


def main() -> None:
    log(f"started (timeout {TIMEOUT:.0f}s)")
    mcp.run()


if __name__ == "__main__":
    main()
