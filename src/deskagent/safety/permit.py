"""RAM-only approvals, one-shot permits and atomic consumption for ticket 03.

An approval is not a permit.  A trusted local confirmation binds the exact
operation bytes, resolved values, resource version, policy revision, task,
epoch, 30-second expiry and single-use nonce.  ``authorize`` rechecks all of
those under the dispatch writer lock and issues an opaque, non-serializable
permit valid for 250 ms.  ``consume`` atomically removes it before checking
the intent, epoch and expiry so a second attempt can never reuse it.
"""

from __future__ import annotations

import hashlib
import threading
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..contracts.actions import Effect, Intent
from ..contracts.errors import StopRequested
from ..contracts.ports import Clock
from ..contracts.types import JsonScalar, new_uuid4
from .scope import (
    DECISIONS,
    ApprovalError,
    Decision,
    DecisionRecord,
    PermitError,
    PolicyDenied,
    SafetyError,
    canonical_digest,
    canonical_json_bytes,
    intent_digest,
    operation_payload,
)
from .stop import DEFAULT_CONTROLLER, StopController

__all__ = [
    "APPROVAL_EXPIRY_NS",
    "APPROVAL_EXPIRY_S",
    "PERMIT_EXPIRY_MS",
    "PERMIT_EXPIRY_NS",
    "Approval",
    "ApprovalDisplay",
    "ApprovalPrompt",
    "Permit",
    "PermitAuthority",
    "TrustedLocalDisplay",
    "authority_for",
    "authorize",
    "begin_approval",
    "consume",
]

APPROVAL_EXPIRY_S = 30
APPROVAL_EXPIRY_NS = APPROVAL_EXPIRY_S * 1_000_000_000
PERMIT_EXPIRY_MS = 250
PERMIT_EXPIRY_NS = PERMIT_EXPIRY_MS * 1_000_000

_AUTHORITIES_LOCK = threading.RLock()
_AUTHORITIES: weakref.WeakKeyDictionary[StopController, PermitAuthority] = (
    weakref.WeakKeyDictionary()
)


def _now(clock: Clock, override: int | None) -> int:
    value = clock.now_ns() if override is None else override
    if type(value) is not int or value < 0:
        raise ValueError("now_ns must be a non-negative integer")
    return value


class _ControllerClock:
    def __init__(self, controller: StopController) -> None:
        self._controller = controller

    def now_ns(self) -> int:
        return self._controller.now_ns()


@dataclass(frozen=True)
class ApprovalDisplay:
    """Exact values shown by the trusted local confirmation UI."""

    operation: str
    account: str
    recipient: str | None
    target: str
    diff: str | None
    amount: str | None
    resolved_values: Mapping[str, JsonScalar]
    resource_version: int
    policy_revision: int
    task_id: str
    epoch: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "account": self.account,
            "recipient": self.recipient,
            "target": self.target,
            "diff": self.diff,
            "amount": self.amount,
            "resolved_values": dict(self.resolved_values),
            "resource_version": self.resource_version,
            "policy_revision": self.policy_revision,
            "task_id": self.task_id,
            "epoch": self.epoch,
        }


@dataclass(frozen=True)
class ApprovalPrompt:
    """Challenge handed to the trusted local display before confirmation."""

    prompt_id: str
    display: ApprovalDisplay
    nonce: str = field(repr=False)
    expires_ns: int
    operation_digest: str = field(repr=False)
    intent_digest: str = field(repr=False)


class Permit:
    """Opaque one-shot permit with unique object identity; never serializable."""

    __slots__ = (
        "_action_id",
        "_approval_nonce",
        "_authority",
        "_consumed",
        "_decision",
        "_effect",
        "_epoch",
        "_expires_ns",
        "_intent_digest",
        "_issued_ns",
        "_nonce",
        "_operation_digest",
        "_permit_id",
        "_revoked",
        "_task_id",
    )
    _action_id: str
    _approval_nonce: str | None
    _authority: PermitAuthority
    _consumed: bool
    _decision: Decision
    _effect: Effect
    _epoch: int
    _expires_ns: int
    _intent_digest: str
    _issued_ns: int
    _nonce: str
    _operation_digest: str
    _permit_id: str
    _revoked: bool
    _task_id: str

    def __init__(
        self,
        *,
        authority: PermitAuthority,
        decision: Decision,
        intent: Intent,
        operation_digest: str,
        intent_digest_value: str,
        approval_nonce: str | None,
        issued_ns: int,
        expires_ns: int,
    ) -> None:
        object.__setattr__(self, "_authority", authority)
        object.__setattr__(self, "_permit_id", new_uuid4())
        object.__setattr__(self, "_nonce", new_uuid4())
        object.__setattr__(self, "_decision", decision)
        object.__setattr__(self, "_action_id", str(intent.action_id))
        object.__setattr__(self, "_effect", intent.effect)
        object.__setattr__(self, "_epoch", int(intent.epoch))
        object.__setattr__(self, "_task_id", str(decision.task_id))
        object.__setattr__(self, "_operation_digest", operation_digest)
        object.__setattr__(self, "_intent_digest", intent_digest_value)
        object.__setattr__(self, "_approval_nonce", approval_nonce)
        object.__setattr__(self, "_issued_ns", issued_ns)
        object.__setattr__(self, "_expires_ns", expires_ns)
        object.__setattr__(self, "_consumed", False)
        object.__setattr__(self, "_revoked", False)

    def __setattr__(self, name: str, value: Any) -> None:
        raise TypeError("Permit objects are immutable and authority-owned")

    def __repr__(self) -> str:
        return (
            f"<Permit id={self._permit_id} action={self._action_id} "
            f"effect={self._effect.value} epoch={self._epoch}>"
        )

    __str__ = __repr__

    def __reduce_ex__(self, protocol: object) -> Any:
        del protocol
        raise TypeError("Permits cannot be serialized or copied")

    def __reduce__(self) -> Any:
        raise TypeError("Permits cannot be serialized or copied")

    def __getstate__(self) -> Any:
        raise TypeError("Permits cannot be serialized or copied")

    def __copy__(self) -> Any:
        raise TypeError("Permits cannot be copied")

    def __deepcopy__(self, memo: object) -> Any:
        del memo
        raise TypeError("Permits cannot be copied")

    @property
    def expires_ns(self) -> int:
        return self._expires_ns

    @property
    def issued_ns(self) -> int:
        return self._issued_ns

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def effect(self) -> Effect:
        return self._effect

    @property
    def action_id(self) -> str:
        return self._action_id

    @property
    def consumed(self) -> bool:
        return self._consumed

    @property
    def revoked(self) -> bool:
        return self._revoked


class Approval:
    """RAM-only trusted local approval; distinct from a permit and single-use."""

    __slots__ = (
        "_approval_id",
        "_authority",
        "_binding_digest",
        "_display",
        "_epoch",
        "_expires_ns",
        "_intent_digest",
        "_invalid",
        "_issued_ns",
        "_nonce",
        "_operation_digest",
        "_policy_revision",
        "_profile_digest",
        "_prompt_id",
        "_resource_version",
        "_task_id",
        "_used",
    )
    _approval_id: str
    _authority: PermitAuthority
    _binding_digest: str
    _display: ApprovalDisplay
    _epoch: int
    _expires_ns: int
    _intent_digest: str
    _issued_ns: int
    _nonce: str
    _operation_digest: str
    _policy_revision: int
    _profile_digest: str
    _prompt_id: str
    _resource_version: int
    _task_id: str
    _used: bool
    _invalid: bool

    def __init__(
        self,
        *,
        authority: PermitAuthority,
        prompt: ApprovalPrompt,
        binding_digest: str,
        issued_ns: int,
        policy_revision: int,
        profile_digest: str,
        resource_version: int,
        task_id: str,
        epoch: int,
        intent_digest_value: str,
    ) -> None:
        object.__setattr__(self, "_authority", authority)
        object.__setattr__(self, "_approval_id", new_uuid4())
        object.__setattr__(self, "_prompt_id", prompt.prompt_id)
        object.__setattr__(self, "_nonce", prompt.nonce)
        object.__setattr__(self, "_display", prompt.display)
        object.__setattr__(self, "_expires_ns", prompt.expires_ns)
        object.__setattr__(self, "_operation_digest", prompt.operation_digest)
        object.__setattr__(self, "_intent_digest", intent_digest_value)
        object.__setattr__(self, "_binding_digest", binding_digest)
        object.__setattr__(self, "_issued_ns", issued_ns)
        object.__setattr__(self, "_policy_revision", policy_revision)
        object.__setattr__(self, "_profile_digest", profile_digest)
        object.__setattr__(self, "_resource_version", resource_version)
        object.__setattr__(self, "_task_id", task_id)
        object.__setattr__(self, "_epoch", epoch)
        object.__setattr__(self, "_used", False)
        object.__setattr__(self, "_invalid", False)

    def __setattr__(self, name: str, value: Any) -> None:
        raise TypeError("Approval objects are immutable and authority-owned")

    def __repr__(self) -> str:
        return (
            f"<Approval id={self._approval_id} task={self._task_id} "
            f"epoch={self._epoch} used={self._used}>"
        )

    __str__ = __repr__

    def __reduce_ex__(self, protocol: object) -> Any:
        del protocol
        raise TypeError("Approvals cannot be serialized or copied")

    def __reduce__(self) -> Any:
        raise TypeError("Approvals cannot be serialized or copied")

    def __getstate__(self) -> Any:
        raise TypeError("Approvals cannot be serialized or copied")

    def __copy__(self) -> Any:
        raise TypeError("Approvals cannot be copied")

    def __deepcopy__(self, memo: object) -> Any:
        del memo
        raise TypeError("Approvals cannot be copied")

    @property
    def display(self) -> ApprovalDisplay:
        return self._display

    @property
    def expires_ns(self) -> int:
        return self._expires_ns

    @property
    def used(self) -> bool:
        return self._used

    @property
    def uid(self) -> str:
        return self._approval_id


@dataclass
class _PromptState:
    prompt: ApprovalPrompt
    decision: Decision
    intent_digest_value: str
    profile_digest: str
    policy_revision: int
    resource_version: int
    task_id: str
    epoch: int
    confirmed: bool = False
    expired_or_used: bool = False


class PermitAuthority:
    """Issues permits for recorded decisions and atomically consumes them."""

    def __init__(
        self,
        controller: StopController | None = None,
        *,
        clock: Clock | None = None,
    ) -> None:
        self.controller = controller if controller is not None else DEFAULT_CONTROLLER
        if not isinstance(self.controller, StopController):
            raise TypeError("controller must be a StopController")
        self.clock: Clock = clock if clock is not None else _ControllerClock(self.controller)
        self._lock = threading.RLock()
        self._live_permits: dict[int, Permit] = {}
        self._issued_permits: list[Permit] = []
        self._prompts: dict[str, _PromptState] = {}
        self._active_prompt_by_action: dict[str, str] = {}
        self._approvals: dict[str, Approval] = {}
        self._stop_hook_name = f"permit-authority:{id(self)}"
        self.controller.register_stop_hook(self._stop_hook_name, self.revoke_all)
        with _AUTHORITIES_LOCK:
            existing = _AUTHORITIES.get(self.controller)
            if existing is None or existing is self:
                _AUTHORITIES[self.controller] = self

    def now_ns(self, override: int | None = None) -> int:
        return _now(self.clock, override)

    def revoke_all(self) -> None:
        """Revoke every live permit and invalidate pending approvals."""
        with self._lock:
            for permit in self._live_permits.values():
                object.__setattr__(permit, "_revoked", True)
            self._live_permits.clear()
            for approval in self._approvals.values():
                object.__setattr__(approval, "_invalid", True)
            self._approvals.clear()
            for state in self._prompts.values():
                state.expired_or_used = True
            self._prompts.clear()
            self._active_prompt_by_action.clear()

    def _check_profile_current(self, record: DecisionRecord, decision: Decision) -> None:
        if record.profile_path:
            from .policy import load_profile

            try:
                profile = load_profile(record.profile_path)
            except SafetyError as exc:
                raise ApprovalError("policy profile is no longer available") from exc
            if profile.policy_revision != decision.policy_revision:
                raise ApprovalError("policy revision changed after classification")
            if profile.digest != decision.profile_digest:
                raise ApprovalError("policy content changed after classification")
        elif record.profile_digest is not None and record.profile_digest != decision.profile_digest:
            raise ApprovalError("profile digest changed after classification")

    def _expected_display(
        self,
        intent: Intent,
        decision: Decision,
    ) -> ApprovalDisplay:
        fields = decision.display
        return ApprovalDisplay(
            operation=f"{intent.op.value}:{intent.target}",
            account=str(fields.get("account") or ""),
            recipient=fields.get("recipient"),
            target=str(fields.get("target") or ""),
            diff=fields.get("diff"),
            amount=fields.get("amount"),
            resolved_values=dict(decision.resolved_values),
            resource_version=decision.resource_version,
            policy_revision=decision.policy_revision,
            task_id=decision.task_id,
            epoch=decision.epoch,
        )

    def _binding_digest(
        self,
        *,
        operation_digest: str,
        intent_digest_value: str,
        nonce: str,
        expires_ns: int,
        display: ApprovalDisplay,
        task_id: str,
        epoch: int,
        policy_revision: int,
        resource_version: int,
        profile_digest: str,
    ) -> str:
        return canonical_digest(
            {
                "operation_digest": operation_digest,
                "intent_digest": intent_digest_value,
                "nonce": nonce,
                "expires_ns": expires_ns,
                "display": display.as_dict(),
                "task_id": task_id,
                "epoch": epoch,
                "policy_revision": policy_revision,
                "resource_version": resource_version,
                "profile_digest": profile_digest,
            }
        )

    def _verify_decision_intent(
        self,
        record: DecisionRecord,
        decision: Decision,
        intent: Intent,
    ) -> str:
        if not decision.allowed:
            raise PolicyDenied(decision.reason)
        if intent.action_id != decision.action_id:
            raise ApprovalError("intent action identity changed")
        if intent_digest(intent) != decision.intent_digest:
            raise ApprovalError("intent values changed after classification")
        if dict(intent.bindings) != dict(decision.resolved_values):
            raise ApprovalError("resolved values changed after classification")
        operation_digest = hashlib.sha256(
            canonical_json_bytes(operation_payload(decision, intent))
        ).hexdigest()
        if operation_digest != decision.operation_digest:
            raise ApprovalError("operation bytes changed after classification")
        if decision.resource_version < 0 or decision.epoch < 0:
            raise ApprovalError("invalid recorded version or epoch")
        if dict(decision.display) != {
            "account": decision.display.get("account"),
            "recipient": decision.display.get("recipient"),
            "target": decision.display.get("target"),
            "diff": decision.display.get("diff"),
            "amount": decision.display.get("amount"),
        }:
            raise ApprovalError("approval display binding is malformed")
        for field_name in decision.required_display_fields:
            if not decision.display.get(field_name):
                raise ApprovalError("required approval display value is missing")
        self._check_profile_current(record, decision)
        return operation_digest

    def begin_approval(
        self,
        intent: Intent,
        *,
        decision: Decision | None = None,
        now_ns: int | None = None,
    ) -> ApprovalPrompt:
        """Create a local 30-second confirmation challenge for a classified commit."""
        record = DECISIONS.peek(intent.action_id)
        if record is None:
            raise PolicyDenied("no policy decision exists for this intent")
        chosen = decision if decision is not None else record.decision
        if chosen != record.decision:
            raise ApprovalError("decision does not match the classified intent")
        if not chosen.allowed:
            raise PolicyDenied(chosen.reason)
        if not chosen.requires_approval:
            raise ApprovalError("this operation does not take an approval")
        if chosen.epoch != intent.epoch:
            raise ApprovalError("decision epoch does not match intent epoch")
        with self.controller.handoff_lock:
            try:
                self.controller.require_active(intent.epoch)
            except StopRequested as exc:
                raise StopRequested("emergency stop latch is asserted") from exc
            operation_digest = self._verify_decision_intent(record, chosen, intent)
            now = self.now_ns(now_ns)
            expires_ns = now + APPROVAL_EXPIRY_NS
            nonce = new_uuid4()
            display = self._expected_display(intent, chosen)
            prompt = ApprovalPrompt(
                prompt_id=new_uuid4(),
                display=display,
                nonce=nonce,
                expires_ns=expires_ns,
                operation_digest=operation_digest,
                intent_digest=chosen.intent_digest,
            )
            state = _PromptState(
                prompt=prompt,
                decision=chosen,
                intent_digest_value=chosen.intent_digest,
                profile_digest=chosen.profile_digest,
                policy_revision=chosen.policy_revision,
                resource_version=chosen.resource_version,
                task_id=chosen.task_id,
                epoch=chosen.epoch,
            )
            with self._lock:
                old_prompt_id = self._active_prompt_by_action.get(chosen.action_id)
                if old_prompt_id is not None:
                    old_state = self._prompts.get(old_prompt_id)
                    if old_state is not None:
                        old_state.expired_or_used = True
                        self._prompts.pop(old_prompt_id, None)
                self._prompts[nonce] = state
                self._active_prompt_by_action[chosen.action_id] = nonce
            return prompt

    def confirm_approval(
        self,
        prompt: ApprovalPrompt,
        *,
        approved: bool = True,
        now_ns: int | None = None,
    ) -> Approval:
        """Called only by the trusted local display after showing exact values."""
        if not isinstance(prompt, ApprovalPrompt):
            raise ApprovalError("a local approval prompt is required")
        now = self.now_ns(now_ns)
        with self._lock:
            state = self._prompts.get(prompt.nonce)
            if state is None or state.expired_or_used or state.prompt.prompt_id != prompt.prompt_id:
                raise ApprovalError("approval prompt is unknown or already used")
            if state.prompt != prompt:
                state.expired_or_used = True
                self._prompts.pop(prompt.nonce, None)
                raise ApprovalError("approval prompt was altered")
            state.expired_or_used = True
            self._prompts.pop(prompt.nonce, None)
            if self._active_prompt_by_action.get(state.decision.action_id) == prompt.nonce:
                self._active_prompt_by_action.pop(state.decision.action_id, None)
            if now > prompt.expires_ns:
                raise ApprovalError("approval prompt expired before confirmation")
            if not approved:
                raise ApprovalError("local operator declined approval")
            if self.controller.stopped or self.controller.epoch != state.epoch:
                raise StopRequested("stop latch or epoch changed before confirmation")
            with self.controller.handoff_lock:
                self.controller.require_active(state.epoch)
                for field_name in state.decision.required_display_fields:
                    if not prompt.display.as_dict().get(field_name):
                        raise ApprovalError("required approval display value is missing")
                binding_digest = self._binding_digest(
                    operation_digest=prompt.operation_digest,
                    intent_digest_value=state.intent_digest_value,
                    nonce=prompt.nonce,
                    expires_ns=prompt.expires_ns,
                    display=prompt.display,
                    task_id=state.task_id,
                    epoch=state.epoch,
                    policy_revision=state.policy_revision,
                    resource_version=state.resource_version,
                    profile_digest=state.profile_digest,
                )
                approval = Approval(
                    authority=self,
                    prompt=prompt,
                    binding_digest=binding_digest,
                    issued_ns=now,
                    policy_revision=state.policy_revision,
                    profile_digest=state.profile_digest,
                    resource_version=state.resource_version,
                    task_id=state.task_id,
                    epoch=state.epoch,
                    intent_digest_value=state.intent_digest_value,
                )
                self._approvals[prompt.nonce] = approval
                return approval

    def _consume_approval(
        self,
        approval: Approval,
        record: DecisionRecord,
        decision: Decision,
        intent: Intent,
        operation_digest: str,
        now_ns: int,
    ) -> None:
        if not isinstance(approval, Approval):
            raise ApprovalError("a trusted local approval is required")
        if approval._authority is not self:
            raise ApprovalError("approval belongs to another authority")
        with self._lock:
            live = self._approvals.get(approval._nonce)
            if live is not approval or approval._used or approval._invalid:
                raise ApprovalError("approval is single-use or already invalid")
            object.__setattr__(approval, "_used", True)
            self._approvals.pop(approval._nonce, None)
            if now_ns > approval._expires_ns:
                object.__setattr__(approval, "_invalid", True)
                raise ApprovalError("approval expired")
            if (
                approval._operation_digest != operation_digest
                or decision.operation_digest != operation_digest
            ):
                object.__setattr__(approval, "_invalid", True)
                raise ApprovalError("operation changed after confirmation")
            if (
                approval._intent_digest != decision.intent_digest
                or intent_digest(intent) != approval._intent_digest
            ):
                object.__setattr__(approval, "_invalid", True)
                raise ApprovalError("intent changed after confirmation")
            if (
                approval._profile_digest != decision.profile_digest
                or approval._policy_revision != decision.policy_revision
                or approval._resource_version != decision.resource_version
                or approval._task_id != decision.task_id
                or approval._epoch != decision.epoch
                or approval._epoch != intent.epoch
            ):
                object.__setattr__(approval, "_invalid", True)
                raise ApprovalError("task, version or policy binding changed")
            expected_display = self._expected_display(intent, decision)
            if approval._display != expected_display:
                object.__setattr__(approval, "_invalid", True)
                raise ApprovalError("displayed values changed after confirmation")
            if dict(expected_display.resolved_values) != dict(intent.bindings):
                object.__setattr__(approval, "_invalid", True)
                raise ApprovalError("resolved values changed after confirmation")
            for field_name in decision.required_display_fields:
                if not approval._display.as_dict().get(field_name):
                    object.__setattr__(approval, "_invalid", True)
                    raise ApprovalError("required approval display value is missing")
            expected_binding = self._binding_digest(
                operation_digest=operation_digest,
                intent_digest_value=decision.intent_digest,
                nonce=approval._nonce,
                expires_ns=approval._expires_ns,
                display=approval._display,
                task_id=decision.task_id,
                epoch=decision.epoch,
                policy_revision=decision.policy_revision,
                resource_version=decision.resource_version,
                profile_digest=decision.profile_digest,
            )
            if expected_binding != approval._binding_digest:
                object.__setattr__(approval, "_invalid", True)
                raise ApprovalError("approval binding digest is invalid")
            self._check_profile_current(record, decision)

    def authorize_record(
        self,
        record: DecisionRecord,
        intent: Intent,
        approval: Approval | None,
        *,
        now_ns: int | None = None,
    ) -> Permit:
        decision = record.decision
        with self.controller.handoff_lock:
            self.controller.require_active(intent.epoch)
            if decision.epoch != intent.epoch or self.controller.epoch != intent.epoch:
                raise StopRequested("intent epoch does not match the active epoch")
            if not decision.allowed:
                raise PolicyDenied(decision.reason)
            operation_digest = self._verify_decision_intent(record, decision, intent)
            now = self.now_ns(now_ns)
            approval_nonce: str | None = None
            if decision.requires_approval:
                if approval is None:
                    raise ApprovalError("a one-use local approval is required")
                self._consume_approval(approval, record, decision, intent, operation_digest, now)
                approval_nonce = approval._nonce
            else:
                if approval is not None:
                    raise ApprovalError("this operation does not take an approval")
            if decision.effect == Effect.DENY:
                raise PolicyDenied(decision.reason)
            permit = Permit(
                authority=self,
                decision=decision,
                intent=intent,
                operation_digest=operation_digest,
                intent_digest_value=decision.intent_digest,
                approval_nonce=approval_nonce,
                issued_ns=now,
                expires_ns=now + PERMIT_EXPIRY_NS,
            )
            with self._lock:
                self.controller.require_active(intent.epoch)
                self._live_permits[id(permit)] = permit
                self._issued_permits.append(permit)
            return permit

    def authorize(
        self,
        intent: Intent,
        approval: Approval | None = None,
        *,
        now_ns: int | None = None,
    ) -> Permit:
        record = DECISIONS.pop(intent.action_id)
        if record is None:
            raise PolicyDenied("no policy decision exists for this intent")
        if record.controller is not self.controller:
            raise PolicyDenied("decision belongs to another stop controller")
        return self.authorize_record(record, intent, approval, now_ns=now_ns)

    def consume(
        self,
        permit: Permit,
        intent: Intent,
        epoch: int,
        *,
        now_ns: int | None = None,
    ) -> None:
        if not isinstance(permit, Permit) or not isinstance(intent, Intent):
            raise PermitError("invalid permit or intent")
        if permit._authority is not self:
            raise PermitError("permit belongs to another authority")
        with self.controller.handoff_lock, self._lock:
            live = self._live_permits.get(id(permit))
            if live is not permit or permit._consumed or permit._revoked:
                if permit._revoked:
                    raise StopRequested("permit was revoked by a stop")
                raise PermitError("permit is one-shot and cannot be reused")
            # Consume atomically before any remaining validation so a
            # failed mismatch can never be retried with the same object.
            object.__setattr__(permit, "_consumed", True)
            self._live_permits.pop(id(permit), None)
            try:
                self.controller.require_active(epoch)
            except StopRequested:
                raise
            now = self.now_ns(now_ns)
            if now > permit._expires_ns:
                raise PermitError("permit expired")
            if epoch != permit._epoch or intent.epoch != epoch:
                raise PermitError("permit epoch mismatch")
            if intent_digest(intent) != permit._intent_digest:
                raise PermitError("permit intent binding mismatch")
            if (
                hashlib.sha256(
                    canonical_json_bytes(operation_payload(permit._decision, intent))
                ).hexdigest()
                != permit._operation_digest
            ):
                raise PermitError("permit operation binding mismatch")
            if permit._decision.action_id != intent.action_id:
                raise PermitError("permit action binding mismatch")

    @property
    def live_permit_count(self) -> int:
        with self._lock:
            return len(self._live_permits)


def authority_for(
    controller: StopController | None = None,
    *,
    clock: Clock | None = None,
) -> PermitAuthority:
    actual = controller if controller is not None else DEFAULT_CONTROLLER
    with _AUTHORITIES_LOCK:
        existing = _AUTHORITIES.get(actual)
        if existing is not None and clock is None:
            return existing
        authority = PermitAuthority(actual, clock=clock)
        _AUTHORITIES[actual] = authority
        return authority


def _resolve_authority(
    record: DecisionRecord,
    authority: PermitAuthority | None,
) -> PermitAuthority:
    if authority is not None:
        if not isinstance(authority, PermitAuthority):
            raise PolicyDenied("invalid permit authority")
        if authority.controller is not record.controller:
            raise PolicyDenied("authority and decision controllers differ")
        return authority
    if isinstance(record.authority, PermitAuthority):
        if record.authority.controller is not record.controller:
            raise PolicyDenied("authority and decision controllers differ")
        return record.authority
    return authority_for(record.controller)


def begin_approval(
    intent: Intent,
    *,
    decision: Decision | None = None,
    now_ns: int | None = None,
    authority: PermitAuthority | None = None,
) -> ApprovalPrompt:
    """Create a trusted local approval prompt after ``classify``."""
    record = DECISIONS.peek(intent.action_id)
    if record is None:
        raise PolicyDenied("no policy decision exists for this intent")
    actual = _resolve_authority(record, authority)
    return actual.begin_approval(intent, decision=decision, now_ns=now_ns)


def authorize(
    intent: Intent,
    approval: Approval | None = None,
    *,
    decision: Decision | None = None,
    now_ns: int | None = None,
    authority: PermitAuthority | None = None,
) -> Permit:
    """Recheck the approval binding and issue one 250 ms RAM-only permit."""
    record = DECISIONS.pop(intent.action_id)
    if record is None:
        raise PolicyDenied("no policy decision exists for this intent")
    actual = _resolve_authority(record, authority)
    if decision is not None and decision != record.decision:
        raise PolicyDenied("decision does not match the classified intent")
    return actual.authorize_record(record, intent, approval, now_ns=now_ns)


def consume(
    permit: Permit,
    intent: Intent,
    epoch: int,
    *,
    now_ns: int | None = None,
    authority: PermitAuthority | None = None,
) -> None:
    """Atomically consume one permit once; mismatches still burn the permit."""
    if not isinstance(permit, Permit):
        raise PermitError("a one-shot Permit object is required")
    actual = authority if authority is not None else permit._authority
    if not isinstance(actual, PermitAuthority):
        raise PermitError("permit authority is invalid")
    actual.consume(permit, intent, epoch, now_ns=now_ns)


class TrustedLocalDisplay:
    """Capability representing the local trusted confirmation UI.

    Only this local object can turn an ``ApprovalPrompt`` into an ``Approval``;
    a provider reply, page or model has no access to it in the runtime.
    """

    def __init__(self, authority: PermitAuthority | None = None) -> None:
        self.authority = authority if authority is not None else authority_for()

    def confirm(
        self,
        prompt: ApprovalPrompt,
        *,
        approved: bool = True,
        now_ns: int | None = None,
    ) -> Approval:
        return self.authority.confirm_approval(prompt, approved=approved, now_ns=now_ns)
