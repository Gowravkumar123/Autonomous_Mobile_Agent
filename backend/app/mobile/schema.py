"""
The device <-> brain contract.

The phone sends OBSERVATIONS (a serialized accessibility tree). The brain replies
with a single ACTION. Everything is plain JSON so the Kotlin client and the Python
brain stay decoupled. This is the most important boundary in the system — keep it
stable and small.
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator


# --------------------------------------------------------------------------- #
# Screen observation (phone -> brain)
# --------------------------------------------------------------------------- #
class UiElement(BaseModel):
    """One node from the Android accessibility tree.

    We identify controls by stable, semantic properties (text / id / role),
    NOT by raw pixel coordinates. `bounds` is kept only as a fallback the
    phone uses to actually tap — the model should target by `ref`.
    """
    ref: int = Field(..., description="Stable index assigned by the serializer this frame.")
    depth: int = Field(0, description="Nesting level in the UI tree (0 = top).")
    parent: int = Field(-1, description="ref of the nearest kept ancestor (-1 = root); groups elements.")
    role: str = Field("", description="e.g. Button, EditText, TextView, CheckBox.")
    text: str = Field("", description="Visible text.")
    desc: str = Field("", description="contentDescription.")
    resource_id: str = Field("", description="Android view id, e.g. com.app:id/search.")
    clickable: bool = False
    editable: bool = False
    scrollable: bool = False
    checked: Optional[bool] = None
    enabled: bool = True
    bounds: list[int] = Field(default_factory=list, description="[left, top, right, bottom] px.")

    def summary(self) -> str:
        """Compact one-line form the LLM reads. Pixel bounds are omitted on purpose."""
        tags = []
        if self.clickable:
            tags.append("clickable")
        if self.editable:
            tags.append("editable")
        if self.scrollable:
            tags.append("scrollable")
        if self.checked is not None:
            tags.append(f"checked={self.checked}")
        if not self.enabled:
            tags.append("disabled")
        label = self.text or self.desc or self.resource_id or self.role or "?"
        extra = f" [{', '.join(tags)}]" if tags else ""
        rid = f" id={self.resource_id}" if self.resource_id else ""
        return f"#{self.ref} {self.role}: {label!r}{rid}{extra}"


class ScreenObservation(BaseModel):
    """A full snapshot of what is currently on screen."""
    app_package: str = ""
    activity: str = ""
    elements: list[UiElement] = Field(default_factory=list)
    # Optional low-res screenshot (base64) for the vision fallback path.
    screenshot_b64: Optional[str] = None
    is_keyboard_open: bool = False
    # Text read from the screenshot (OCR) for sparse screens: [{text, x, y, conf}], x/y =
    # normalized box centre. Filled by the brain, NOT sent by the device; the policy uses
    # it to see what a coordinate tap would hit.
    ocr_items: list[dict] = Field(default_factory=list)

    def render_for_llm(self, limit: int = 120) -> str:
        head = f"App: {self.app_package or 'unknown'}  Screen: {self.activity or '?'}"
        lines = [el.summary() for el in self.elements[:limit]]
        more = "" if len(self.elements) <= limit else f"\n… (+{len(self.elements) - limit} more elements)"
        return head + "\n" + "\n".join(lines) + more


# --------------------------------------------------------------------------- #
# Actions (brain -> phone)
# --------------------------------------------------------------------------- #
class ActionType(str, Enum):
    TAP = "tap"
    DOUBLE_TAP = "double_tap"  # double-click an element (desktop: edit text on a web canvas)
    TAP_XY = "tap_xy"      # tap a point (normalized x/y) when no element ref is available
    TYPE = "type"
    ENTER = "enter"        # press the keyboard Go/Search/Enter to submit the current field
    SCROLL = "scroll"
    SWIPE = "swipe"
    BACK = "back"
    HOME = "home"
    OPEN_APP = "open_app"
    WAIT = "wait"
    CALL_TOOL = "call_tool"      # invoke a registered tool (built-in or MCP) with JSON args
    # Terminal / control signals (handled by the brain, surfaced to the phone/UI):
    ASK_USER = "ask_user"        # need a clarification before proceeding
    REQUEST_APPROVAL = "approve" # sensitive step: hand control to the user
    DONE = "done"                # task goal verified complete
    FAIL = "fail"                # cannot safely proceed


class AgentAction(BaseModel):
    """A single decision from the brain. Exactly one action per step."""
    type: ActionType
    ref: Optional[int] = Field(None, description="Target element ref (for tap/type/scroll).")
    text: Optional[str] = Field(None, description="Text to type, app to open, or message to the user.")
    direction: Optional[Literal["up", "down", "left", "right"]] = None
    seconds: Optional[float] = Field(None, description="For WAIT.")
    x: Optional[float] = Field(None, description="For tap_xy: horizontal position, 0.0-1.0 of screen width.")
    y: Optional[float] = Field(None, description="For tap_xy: vertical position, 0.0-1.0 of screen height.")
    # The model's own narration — shown in the UI log and used for verification.
    thought: str = ""
    expectation: str = Field("", description="What the screen should look like if this worked.")
    # For ASK_USER: concrete choices to offer the user (so the phone can read/show them).
    options: list[str] = Field(default_factory=list,
                               description="2-5 short choices to present when type=ask_user.")
    # For CALL_TOOL: registered tool name and its JSON arguments.
    tool: Optional[str] = Field(None, description="Tool name from the AVAILABLE TOOLS list.")
    args: dict[str, Any] = Field(default_factory=dict, description="Tool arguments (JSON).")
    # Live planning: which PLAN step (1-based) this action works on, and whether the model
    # found the plan no longer fits the screen (-> the strategist rewrites the rest).
    plan_step: Optional[int] = None
    replan: bool = False

    # Risk metadata filled in by the policy engine (NOT trusted from the LLM).
    risk_level: int = 0
    risk_reason: str = ""

    @field_validator("args", mode="before")
    @classmethod
    def _coerce_args(cls, v: Any) -> dict:
        # Models emit "args": null for non-tool actions, or a JSON string instead of an object.
        if v is None or v == "":
            return {}
        if isinstance(v, str):
            import json
            try:
                parsed = json.loads(v)
                return parsed if isinstance(parsed, dict) else {}
            except ValueError:
                return {}
        return v

    @field_validator("plan_step", mode="before")
    @classmethod
    def _coerce_step(cls, v: Any) -> Optional[int]:
        try:
            return int(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    @field_validator("replan", mode="before")
    @classmethod
    def _coerce_replan(cls, v: Any) -> bool:
        return str(v).strip().lower() in ("true", "1", "yes") if v is not None else False

    @field_validator("options", mode="before")
    @classmethod
    def _coerce_options(cls, v: Any) -> list:
        # The model emits "options": null for non-ask actions — treat as empty, and be
        # lenient if it returns a single string instead of a list.
        if v is None:
            return []
        if isinstance(v, str):
            return [v] if v.strip() else []
        return v


class Observation(BaseModel):
    """Envelope a device sends up the WebSocket."""
    task_id: str
    step_id: int
    screen: ScreenObservation


class ApprovalRequest(BaseModel):
    task_id: str
    step_id: int
    title: str
    summary: str
    amount: Optional[float] = None
    reason: str = ""
    risk_level: int = 0     # 4 = payment/auth: never approvable by voice alone
    code: str = ""          # code Zoro wants to run on the user's PC (shown verbatim)
    voice_ok: bool = True   # False: no plain spoken yes (code: only the VERIFIED voice)
    purpose: str = ""       # what the code is for, in plain words (read out by voice)


class ApprovalResponse(BaseModel):
    task_id: str
    step_id: int
    approved: bool
    note: str = ""
