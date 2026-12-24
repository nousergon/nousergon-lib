"""vCPU-runaway responder: stops off-policy EC2 instances when a vCPU alarm fires.

Lambda handler: ``nousergon_lib.vcpu_responder.handler``. Deploy-time input
assembly: ``python -m nousergon_lib.vcpu_responder.declared_sources``. Scheduled
drill of the live function: ``python -m nousergon_lib.vcpu_responder.drill``. See
:mod:`nousergon_lib.vcpu_responder.responder` for the decision, the modes and
the configuration.
"""

from __future__ import annotations

from nousergon_lib.vcpu_responder.responder import (
    ON_POLICY,
    PROTECTED,
    STOP_CANDIDATE,
    Config,
    ConfigIncomplete,
    PagingFailed,
    classify,
    handler,
    respond,
)

__all__ = [
    "ON_POLICY",
    "PROTECTED",
    "STOP_CANDIDATE",
    "Config",
    "ConfigIncomplete",
    "PagingFailed",
    "classify",
    "handler",
    "respond",
]
