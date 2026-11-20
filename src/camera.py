from __future__ import annotations

import asyncio
import inspect
from collections.abc import Awaitable, Callable

import flet as ft

try:
    import flet_camera as fc
except ImportError:  # pragma: no cover - optional runtime dependency
    fc = None

_DIALOG_BG = "#1C2028"
_PREVIEW_BG = "#111318"
_BORDER_COLOR = "#2A303B"
_TEXT_COLOR = "#E6EAEF"
_MUTED_COLOR = "#8E97A4"
_ACCENT_COLOR = "#7FA99B"


def is_camera_available() -> bool:
    """Return True if the optional flet-camera extension is installed."""
    return fc is not None


async def open_camera_dialog(
    page: ft.Page,
    on_photo_captured: Callable[[bytes], Awaitable[None] | None],
    on_unavailable: Callable[[str], None] | None = None,
) -> None:
    """Open a simple camera preview dialog and deliver captured JPEG bytes."""
    if fc is None:
        if on_unavailable:
            on_unavailable("Camera is not available — use Photos instead.")
        return

    camera = fc.Camera(expand=True, preview_enabled=True)
    status_text = ft.Text("Starting camera...", size=13, color=_MUTED_COLOR)
    closed = False
    capturing = False

    def close_dialog(_: object = None) -> None:
        nonlocal closed
        if closed:
            return
        closed = True
        try:
            page.pop_dialog()
        except Exception:
            pass
        page.update()

    def handle_dismiss(_: object = None) -> None:
        nonlocal closed
        closed = True

    async def handle_capture(_: object) -> None:
        nonlocal capturing
        if capturing or closed:
            return
        capturing = True
        capture_btn.disabled = True
        status_text.value = "Saving photo..."
        page.update()

        try:
            photo_bytes = await camera.take_picture()
        except Exception:
            close_dialog()
            if on_unavailable:
                on_unavailable("Could not take photo — use Photos instead.")
            return

        close_dialog()
        if photo_bytes:
            result = on_photo_captured(photo_bytes)
            if inspect.isawaitable(result):
                await result
        elif on_unavailable:
            on_unavailable("No photo captured — please try again.")

    capture_btn = ft.Button(
        content="Take Photo",
        icon=ft.Icons.CAMERA_ALT,
        disabled=True,
        style=ft.ButtonStyle(
            bgcolor=_ACCENT_COLOR,
            color="#111318",
        ),
        on_click=handle_capture,
    )
    close_btn = ft.TextButton(
        content="Close",
        style=ft.ButtonStyle(color=_MUTED_COLOR),
        on_click=close_dialog,
    )

    dialog = ft.AlertDialog(
        modal=False,
        bgcolor=_DIALOG_BG,
        title=ft.Text("Take Photo", size=17, color=_TEXT_COLOR),
        content=ft.Column(
            tight=True,
            spacing=10,
            controls=[
                ft.Container(
                    width=320,
                    height=360,
                    bgcolor=_PREVIEW_BG,
                    border_radius=12,
                    border=ft.Border.all(1, _BORDER_COLOR),
                    clip_behavior=ft.ClipBehavior.HARD_EDGE,
                    content=camera,
                ),
                status_text,
            ],
        ),
        actions=[close_btn, capture_btn],
        actions_alignment=ft.MainAxisAlignment.END,
        on_dismiss=handle_dismiss,
    )

    page.show_dialog(dialog)
    page.update()

    # Wait briefly so the Camera control is attached to the page before invoking methods.
    await asyncio.sleep(0.1)
    if closed:
        return

    try:
        cameras = await camera.get_available_cameras()
        if closed:
            return
        if not cameras:
            close_dialog()
            if on_unavailable:
                on_unavailable("No camera found — use Photos instead.")
            return

        back_dir = getattr(getattr(fc, "CameraLensDirection", None), "BACK", None)
        chosen = next(
            (cam for cam in cameras if back_dir is not None and getattr(cam, "lens_direction", None) == back_dir),
            cameras[0],
        )
        await camera.initialize(
            description=chosen,
            resolution_preset=fc.ResolutionPreset.HIGH,
            enable_audio=False,
        )
        if closed:
            return
        status_text.value = "Ready"
        capture_btn.disabled = False
        page.update()
    except Exception:
        if not closed:
            close_dialog()
        if on_unavailable:
            on_unavailable("Camera unavailable on this device — use Photos instead.")
