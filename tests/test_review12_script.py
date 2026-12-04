"""Review 12: quiet (unverified) echo of AdPilot's ack, transcribed in the other script, after a held lone haan."""
import pytest
from tests.test_session import mk  # noqa
import importlib.util, sys
spec = importlib.util.spec_from_file_location("r12", "/tmp/claude-1000/s/310604155754/scratchpad/review12/test_r12_join.py")
r12 = importlib.util.module_from_spec(spec); spec.loader.exec_module(r12)


@pytest.mark.parametrize("reply,frag", [("Theek hai,", "ठीक है,"), ("Okay,", "Ok."), ("Theek hai,", "Thik hai,")])
async def test_unverified_echo_other_spelling(mk, reply, frag):
    # 'Haan' alone said 9.0-9.3 (or a murmur heard as haan); AdPilot ack at 10.1; quiet echo transcribed at 10.3
    p = await r12.split(mk, r12.Q_HI, reply, frag, speak_until=9.3)
    print(f"SCRIPT reply={reply!r} frag={frag!r} -> {p.state} approval_text={p.approval_text!r}")
