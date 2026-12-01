"""Steam Deck controller for the E1 Mini WebSocket firmware."""

import argparse
import asyncio
import json
import math
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import pygame
from pygame._sdl2 import controller
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException


# 日常配置。直接修改下面的值，重启程序后生效。启动参数可临时覆盖默认值。
# 填写确认过的飞控地址，例如 "ws://192.168.4.1:81"。None 表示只做离线预览。
DEFAULT_DRONE_URL = "ws://192.168.4.1:81"

# 油门指令上限。0.35 是拆桨联调的 35% 上限，1.0 对应网页的全油门范围。
DEFAULT_THROTTLE_LIMIT = 1

# 悬停预设。None 表示未配置。可填实测比例，例如 0.28 表示 28%。
# 预设须大于零且低于油门上限。解锁后按 Y 才启用，启用后松杆回到该值。
DEFAULT_HOVER_THROTTLE = 0.45

# 油门变化速度。0.25 表示每秒最多变化 25 个百分点，回到悬停预设也用这个速度。的
THROTTLE_RATE = 0.25

# 摇杆松手时的原始读数，按窗口的 Lx、Ly、Rx、Ry 顺序填写。
DEFAULT_STICK_CENTERS = (0, 0, 0, 0)

# 回中死区。0.08 表示中心附近 8% 的行程视为零输入。
DEFAULT_STICK_DEADZONE = 0.08

AXES = (
    pygame.CONTROLLER_AXIS_LEFTX,
    pygame.CONTROLLER_AXIS_LEFTY,
    pygame.CONTROLLER_AXIS_RIGHTX,
    pygame.CONTROLLER_AXIS_RIGHTY,
)
AXIS_NAMES = ("leftx", "lefty", "rightx", "righty")
BUTTONS = {
    pygame.CONTROLLER_BUTTON_START: "enable",
    pygame.CONTROLLER_BUTTON_A: "arm",
    pygame.CONTROLLER_BUTTON_B: "disarm",
    pygame.CONTROLLER_BUTTON_X: "stop",
    pygame.CONTROLLER_BUTTON_Y: "hover",
}
KEYS = {
    pygame.K_RETURN: "enable",
    pygame.K_a: "arm",
    pygame.K_b: "disarm",
    pygame.K_x: "stop",
    pygame.K_y: "hover",
}
PROTOCOL_BUTTONS = {"arm": 0, "disarm": 1, "stop": 2}
MIN_SEND_INTERVAL = 0.05
IDLE_SEND_INTERVAL = 0.20
STATUS_TIMEOUT = 1.0
INPUT_TIMEOUT = 0.25
BUTTON_DURATION = 0.10
STABILIZED_MODE = 1
AUTO_LAND_MODE = 4
STABILIZED_MODE_BUTTON = 6
MODE_SWITCH_RETRY_INTERVAL = 0.40
MODE_SWITCH_TIMEOUT = 2.0


def normalize(raw, center, deadzone):
    spread = 32767 - center if raw >= center else 32768 + center
    value = (raw - center) / spread
    return math.copysign(max(0, abs(value) - deadzone) / (1 - deadzone), value)


@dataclass
class Controls:
    throttle: float = 0
    hover_enabled: bool = False

    def frame(self, axes, dt, limit, hover_throttle=None):
        left_x, left_y, right_x, right_y = axes
        step = THROTTLE_RATE * dt
        # 预设模式以悬停油门为中点，向上和向下分别映射到上限与零油门。
        if self.hover_enabled and hover_throttle is not None:
            span = hover_throttle if left_y > 0 else limit - hover_throttle
            target = hover_throttle - left_y * span
            change = max(-step, min(step, target - self.throttle))
        else:
            # 普通模式按住左杆逐步增减油门，回中保持当前值。
            change = -left_y * step
        self.throttle = min(limit, max(0, self.throttle + change))
        # 飞控协议中，0% 油门对应 -100，100% 对应 +100。
        return (
            round(self.throttle * 200 - 100),
            round(right_x * 100),
            round(-right_y * 100),
            round(left_x * 100),
        )


NEUTRAL = (-100, 0, 0, 0)


class Link:
    def __init__(self, socket):
        self.socket = socket
        self.mode = None
        self.armed = None
        self.warning = ""
        self.status_at = time.monotonic()
        self.button_confirmation = None
        self.last_sent = None
        self.sent_at = -math.inf
        self.reader = asyncio.create_task(self.read_status())

    async def read_status(self):
        async for message in self.socket:
            try:
                status = json.loads(message)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(status, dict):
                continue
            if isinstance(status.get("warn"), str):
                self.warning = status["warn"]
            mode = status.get("m")
            armed = status.get("arm")
            if type(mode) is int and type(armed) in (bool, int) and armed in (0, 1):
                self.mode = mode
                self.armed = bool(armed)
                self.status_at = time.monotonic()
                if status.get("rt") == 2 and status.get("bs") == 0:
                    self.button_confirmation = status.get("bi"), self.armed

    async def send(self, payload):
        payload["ts"] = int(time.monotonic() * 1000) & 0xFFFFFFFF
        await asyncio.wait_for(self.socket.send(json.dumps(payload)), INPUT_TIMEOUT)

    async def send_axes(self, frame, now):
        elapsed = now - self.sent_at
        changed = frame != self.last_sent and elapsed >= MIN_SEND_INTERVAL
        if changed or elapsed >= IDLE_SEND_INTERVAL:
            throttle, roll, pitch, yaw = frame
            await self.send({"t": 1, "th": throttle, "r": roll, "p": pitch, "y": yaw})
            self.sent_at = now
            self.last_sent = frame

    async def button(self, index, pressed):
        await self.send({"t": 2, "b": index, "s": int(pressed)})

    async def close(self):
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        await self.socket.close()


class Remote:
    def __init__(self, args):
        self.args = args
        self.link = None
        self.controls = Controls()
        self.phase = "Preview"
        self.message = "Preview reads the sticks locally. No commands are sent."
        self.last_session = ""
        self.deadline = 0
        self.next_mode_request = 0
        self.release = None
        self.requested_button = None

    async def reset(self, message):
        link, self.link = self.link, None
        if link:
            sent_throttle = link.last_sent[0] if link.last_sent else "-"
            self.last_session = (f"Last session: mode={link.mode}, armed={link.armed}, "
                                 f"last sent th={sent_throttle}")
        self.controls = Controls()
        self.phase = "Preview"
        self.message = message
        self.release = None
        self.requested_button = None
        if link:
            await link.close()

    async def enable(self):
        if not self.args.url:
            self.message = "Preview only. Supply --url to connect."
            return
        aircraft = urlsplit(self.args.url).hostname
        try:
            socket = await connect(self.args.url, proxy=None, open_timeout=1, close_timeout=0.25,
                                   max_size=65536, max_queue=4)
        except (OSError, TimeoutError):
            self.message = f"Cannot reach {aircraft}. Check aircraft power and Deck Wi-Fi."
            return
        except WebSocketException:
            self.message = f"WebSocket rejected by {aircraft}. Check the aircraft URL."
            return
        self.link = Link(socket)
        self.phase = "Checking aircraft"
        self.message = "Waiting for stabilized mode and disarmed status."

    async def press_button(self, index, now):
        await self.link.button(index, True)
        self.release = index, now + BUTTON_DURATION

    async def action(self, name, axes):
        now = time.monotonic()
        if name == "enable" and self.link is None:
            if any(axes):
                self.message = "Center both sticks before enabling."
            else:
                await self.enable()
            return
        if not self.link:
            return

        if name == "hover":
            if self.args.hover_throttle is None or self.phase != "Armed" or self.link.armed is not True:
                self.message = "Hover preset requires --hover-throttle and confirmed arm."
            elif self.controls.hover_enabled:
                self.controls.hover_enabled = False
                self.message = "Hover preset off. Lower throttle to land."
            elif self.controls.throttle <= 0 or axes[1]:
                self.message = "Set nonzero throttle and center the left stick vertically first."
            else:
                self.controls.hover_enabled = True
                self.message = "Hover preset on. Press Y again before landing."
            return

        if name == "arm":
            if (self.phase != "Ready" or any(axes) or self.link.armed is not False
                    or self.link.mode != STABILIZED_MODE
                    or now - self.link.status_at > STATUS_TIMEOUT):
                self.message = "Arm requires Ready status and centered sticks."
                return
            self.phase = "Arming"
        elif name in ("disarm", "stop"):
            if self.phase == "Stopping" and (name == "disarm" or self.requested_button == 2):
                return
            if self.release:
                await self.link.button(self.release[0], False)
            self.controls = Controls()
            self.phase = "Stopping"
        else:
            return

        index = PROTOCOL_BUTTONS[name]
        self.link.button_confirmation = None
        self.requested_button = index
        await self.press_button(index, now)
        self.deadline = now + STATUS_TIMEOUT
        self.message = f"Waiting for aircraft to confirm {name}."

    async def update(self, axes, dt, now):
        link = self.link
        if not link:
            return
        if link.reader.done() or now - link.status_at > STATUS_TIMEOUT:
            await self.reset("Aircraft status lost. Check the aircraft before reconnecting.")
            return

        if self.phase in ("Checking aircraft", "Recovering mode") and link.armed is True:
            if link.mode == AUTO_LAND_MODE:
                await self.reset("Auto landing active. Wait for the motors to stop, then press Start.")
            else:
                await self.reset("Aircraft already armed. Use the active controller to stop it.")
            return

        if self.release and now >= self.release[1]:
            await link.button(self.release[0], False)
            self.release = None

        # 模式 4 可以在自动降落停机后保留。仅在飞控报告已上锁时切回自稳。
        if self.phase == "Checking aircraft" and link.mode == AUTO_LAND_MODE and link.armed is False:
            self.phase = "Recovering mode"
            self.deadline = now + MODE_SWITCH_TIMEOUT
            self.next_mode_request = now
            self.message = "Aircraft is disarmed. Requesting stabilized mode."

        recovering = self.phase == "Recovering mode" and link.mode == AUTO_LAND_MODE
        if link.mode not in (None, STABILIZED_MODE) and self.phase != "Stopping" and not recovering:
            await self.reset(f"Unexpected mode {link.mode}. Select stabilized mode on the aircraft.")
            return

        match self.phase:
            case "Recovering mode":
                if link.mode == STABILIZED_MODE and self.release is None:
                    self.phase = "Checking aircraft"
                    self.message = "Stabilized mode restored. Checking zero throttle."
                elif now > self.deadline:
                    await self.reset("Mode 4 recovery timed out. Check aircraft status before retrying.")
                    return
                elif recovering and self.release is None and now >= self.next_mode_request:
                    await self.press_button(STABILIZED_MODE_BUTTON, now)
                    self.next_mode_request = now + MODE_SWITCH_RETRY_INTERVAL
            case "Checking aircraft":
                if link.armed is False and link.last_sent == NEUTRAL and link.status_at >= link.sent_at:
                    self.phase = "Ready"
                    self.message = "Zero throttle. Press A to arm."
            case "Ready":
                if link.armed is True:
                    await self.reset("Unexpected arm status. Check the aircraft.")
                    return
            case "Arming":
                if link.button_confirmation == (0, True) and link.armed is True and not any(axes):
                    self.phase = "Armed"
                    self.message = "Control active. B disarms. X stops motors."
                elif now > self.deadline:
                    self.message = link.warning or "Arm was not confirmed with centered sticks. Requesting disarm."
                    await self.action("disarm", axes)
                    return
            case "Armed":
                if link.armed is False:
                    await self.reset(link.warning or "Aircraft disarmed.")
                    return
            case "Stopping":
                if link.button_confirmation == (self.requested_button, False) and link.armed is False:
                    await self.reset("Aircraft confirms disarmed.")
                    return
                if now > self.deadline:
                    await self.reset("Stop was not confirmed. Check the aircraft.")
                    return

        frame = NEUTRAL
        if self.phase == "Armed":
            frame = self.controls.frame(axes, dt, self.args.throttle_limit, self.args.hover_throttle)
        await link.send_axes(frame, now)


def find_gamepad(index):
    if index >= controller.get_count() or not controller.is_controller(index):
        return None
    gamepad = controller.Controller(index)
    if all(gamepad.get_mapping().get(axis) for axis in AXIS_NAMES):
        return gamepad
    gamepad.quit()
    return None


def draw_stick(screen, font, center, axes, label, active):
    radius = 64
    x, y = axes
    px, py = center
    pygame.draw.circle(screen, "#101820", center, radius)
    pygame.draw.circle(screen, "#567080", center, radius, 2)
    pygame.draw.line(screen, "#405360", (px - radius, py), (px + radius, py))
    pygame.draw.line(screen, "#405360", (px, py - radius), (px, py + radius))
    scale = (radius - 11) / max(1, math.hypot(x, y))
    point = (px + round(x * scale), py + round(y * scale))
    pygame.draw.circle(screen, "#7fe5c1" if active else "#60727d", point, 11)
    text = font.render(label, True, "#f1f5f9")
    screen.blit(text, text.get_rect(midtop=(px, py + radius + 8)))


def draw(screen, font, gamepad, raw, axes, remote, cursor_status):
    screen.fill("#18212a")
    link = remote.link
    sent_frame = "-"
    if link and link.last_sent is not None:
        throttle, roll, pitch, yaw = link.last_sent
        sent_frame = f"th={throttle}   r={roll}   p={pitch}   y={yaw}"
    limit = " (at limit)" if remote.controls.throttle >= remote.args.throttle_limit else ""
    rows = [
        "E1 Mini  /  Steam Deck",
        f"Controller: {gamepad.name}" if gamepad else "No mapped four-axis controller",
        "Raw Lx / Ly / Rx / Ry   " + "   ".join(f"{value:6d}" for value in raw),
        "Axes                    " + "   ".join(f"{value:+.2f}" for value in axes),
        f"Throttle: {remote.controls.throttle:.0%}    Limit: {remote.args.throttle_limit:.0%}{limit}",
        f"Last WebSocket frame: {sent_frame}",
        f"Session: {remote.phase}" + (f"    Mode: {link.mode}    Armed: {link.armed}" if link else ""),
        remote.message,
        (link.warning if link else remote.last_session)[:95],
        (f"Hover preset: {remote.args.hover_throttle:.0%}    "
         f"{'ON' if remote.controls.hover_enabled else 'OFF'}    Y: toggle"
         if remote.args.hover_throttle is not None else "Hover preset: not configured"),
        "START / Enter: enable   A: arm   B: disarm   X: emergency stop",
        f"{cursor_status}   Esc: close window",
    ]
    for row, label in enumerate(rows):
        screen.blit(font.render(label, True, "#f1f5f9"), (20, 15 + 28 * row))
    draw_stick(screen, font, (315, 425), axes[:2], "Left stick input", gamepad is not None)
    draw_stick(screen, font, (555, 425), axes[2:], "Right stick input", gamepad is not None)
    pygame.display.flip()


async def run(args):
    pygame.display.init()
    pygame.font.init()
    controller.init()
    screen = pygame.display.set_mode((870, 530))
    pygame.display.set_caption("E1 Mini Remote")
    font = pygame.font.Font(None, 24)
    remote = Remote(args)
    gamepad = None
    pressed = set()
    axes = (0,) * 4
    raw = (0,) * 4
    last_tick = time.monotonic()
    lock_requested = False
    cursor_status = "Pointer free"
    try:
        while True:
            now = time.monotonic()
            dt, last_tick = now - last_tick, now
            events = pygame.event.get()
            if any(event.type == pygame.QUIT or
                   (event.type == pygame.KEYDOWN and event.key == pygame.K_ESCAPE) for event in events):
                return

            focus_lost = any(event.type == pygame.WINDOWFOCUSLOST for event in events)
            if remote.link and (focus_lost or not pygame.key.get_focused() or dt > INPUT_TIMEOUT):
                await remote.reset("Window or input sampling interrupted. Check the aircraft.")

            if gamepad and not gamepad.attached():
                await remote.reset("Controller disconnected. Check the aircraft.")
                gamepad.quit()
                gamepad = None
                pressed.clear()
                axes = raw = (0,) * 4

            if gamepad is None:
                gamepad = find_gamepad(args.controller)
                if gamepad:
                    pressed = {button for button in BUTTONS if gamepad.get_button(button)}
            if gamepad:
                raw = tuple(gamepad.get_axis(axis) for axis in AXES)
                axes = tuple(normalize(value, center, args.deadzone)
                             for value, center in zip(raw, args.centers))
                buttons = {button for button in BUTTONS if gamepad.get_button(button)}
                actions = {BUTTONS[button] for button in buttons - pressed}
                pressed = buttons
                actions.update(KEYS[event.key] for event in events
                               if event.type == pygame.KEYDOWN and event.key in KEYS)
                try:
                    if pygame.key.get_focused() and not focus_lost:
                        for action in ("stop", "disarm", "enable", "arm", "hover"):
                            if action in actions:
                                opening_link = action == "enable" and remote.link is None
                                await remote.action(action, axes)
                                if opening_link and remote.link:
                                    # 连接握手发生在启用控制前，不能算作飞行输入采集停顿。
                                    last_tick = time.monotonic()
                                break
                    if remote.link and not pygame.key.get_focused():
                        await remote.reset("Window lost focus. Check the aircraft.")
                    await remote.update(axes, dt, time.monotonic())
                except (OSError, ValueError, TimeoutError, WebSocketException) as error:
                    await remote.reset(f"Connection interrupted ({type(error).__name__}). Check the aircraft.")

            lock_cursor = (args.lock_cursor and gamepad is not None
                           and not focus_lost and pygame.key.get_focused())
            if lock_cursor != lock_requested:
                lock_requested = lock_cursor
                try:
                    pygame.mouse.set_relative_mode(lock_cursor)
                except pygame.error:
                    cursor_status = "Pointer lock unavailable"
                else:
                    cursor_status = "Pointer locked" if pygame.mouse.get_relative_mode() else "Pointer free"
            draw(screen, font, gamepad, raw, axes, remote, cursor_status)
            await asyncio.sleep(1 / 60)
    finally:
        try:
            await remote.reset("Closed.")
        finally:
            if gamepad:
                gamepad.quit()
            pygame.quit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=DEFAULT_DRONE_URL,
                        help="confirmed aircraft WebSocket URL, e.g. ws://192.168.4.1:81")
    parser.add_argument("--controller", type=int, default=0, help="SDL controller index")
    parser.add_argument("--centers", type=int, nargs=4, default=DEFAULT_STICK_CENTERS,
                        metavar=("LX", "LY", "RX", "RY"))
    parser.add_argument("--deadzone", type=float, default=DEFAULT_STICK_DEADZONE)
    parser.add_argument("--throttle-limit", type=float, default=DEFAULT_THROTTLE_LIMIT,
                        help="maximum throttle fraction")
    parser.add_argument("--hover-throttle", type=float, default=DEFAULT_HOVER_THROTTLE,
                        help="optional center-stick throttle fraction")
    cursor = parser.add_mutually_exclusive_group()
    cursor.add_argument("--lock-cursor", action="store_true",
                        help="lock and hide the desktop pointer while the window is focused")
    cursor.add_argument("--free-cursor", dest="lock_cursor", action="store_false",
                        help=argparse.SUPPRESS)
    parser.set_defaults(lock_cursor=False)
    args = parser.parse_args()
    if args.controller < 0 or any(abs(center) > 16000 for center in args.centers):
        parser.error("controller index must be nonnegative and centers must be in [-16000, 16000]")
    if not 0 <= args.deadzone < 1 or not 0 < args.throttle_limit <= 1:
        parser.error("deadzone must be in [0, 1) and throttle limit in (0, 1]")
    if args.hover_throttle is not None and not 0 < args.hover_throttle < args.throttle_limit:
        parser.error("hover throttle must be positive and below the throttle limit")
    if args.url:
        try:
            url = urlsplit(args.url)
            valid = url.scheme in ("ws", "wss") and bool(url.hostname) and not url.fragment
        except ValueError:
            valid = False
        if not valid:
            parser.error("provide a ws:// or wss:// URL")
    try:
        asyncio.run(run(args))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
