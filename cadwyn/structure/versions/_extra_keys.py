"""`cadwyn_core.structure.versions._extra_keys` under its old name, as the same module object."""

import sys
from typing import TYPE_CHECKING

from cadwyn_core.structure.versions import _extra_keys

if TYPE_CHECKING:
    # Type checkers don't see the module that replaces this one in `sys.modules`
    from cadwyn_core.structure.versions._extra_keys import *  # noqa: F403

sys.modules[__name__] = _extra_keys
