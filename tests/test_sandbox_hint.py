"""The start-up check's hint, chosen by bubblewrap's own message."""

import stat
import tempfile
import unittest
from pathlib import Path
from shutil import which
from unittest import mock

from test_gate_sandbox import needs_sandbox

from tenx.sandbox import (
    APPARMOR_HINT,
    NO_USER_NAMESPACES_HINT,
    REFUSED_RIGHTS_HINT,
    SETUP_HINT,
    Bubblewrap,
    SandboxError,
    bwrap_reason,
    check,
    default_sandbox,
    disables_userns,
    setup_hint,
)

# bubblewrap 0.9.0's messages, as it prints them: upstream's source, and
# Ubuntu's package where it words one differently.
UID_MAP = "bwrap: setting up uid map: Permission denied"
LOOPBACK = "bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted"
NO_PERMISSION_UPSTREAM = (
    "bwrap: No permissions to creating new namespace, likely because the kernel does not "
    "allow non-privileged user namespaces. On e.g. debian this can be enabled with "
    "'sysctl kernel.unprivileged_userns_clone=1'."
)
NO_PERMISSION_UBUNTU = (
    "bwrap: No permissions to create new namespace, likely because the kernel does not "
    "allow non-privileged user namespaces. See <https://deb.li/bubblewrap> or "
    "<file:///usr/share/doc/bubblewrap/README.Debian.gz>."
)
NO_SUPPORT = (
    "bwrap: Creating new namespace failed, likely because the kernel does not support "
    "user namespaces.  bwrap must be installed setuid on such systems."
)
USED_UP = (
    "bwrap: Creating new namespace failed: nesting depth or "
    "/proc/sys/user/max_*_namespaces exceeded (ENOSPC)"
)
MOUNT = "bwrap: Can't mount tmpfs on /newroot/var/tmp: No such file or directory"


class SetupHintTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.switch = Path(tmp.name) / "apparmor_restrict_unprivileged_userns"

    def hint(self, reason: str, switch: str | None) -> str:
        if switch is not None:
            self.switch.write_text(switch, encoding="ascii")
        return setup_hint(reason, restriction=self.switch)

    def test_apparmor_named_as_the_cause_only_where_its_restriction_is_on(self):
        for reason in (UID_MAP, LOOPBACK):
            with self.subTest(reason=reason):
                self.assertEqual(self.hint(reason, "1\n"), APPARMOR_HINT)

    def test_a_refused_namespace_without_the_restriction_is_not_blamed_on_it(self):
        for reason in (UID_MAP, LOOPBACK):
            for switch in ("0\n", None, "x\n"):
                with self.subTest(reason=reason, switch=switch):
                    self.switch.unlink(missing_ok=True)
                    self.assertEqual(self.hint(reason, switch), REFUSED_RIGHTS_HINT)

    def test_user_namespaces_off_or_used_up(self):
        for reason in (NO_PERMISSION_UPSTREAM, NO_PERMISSION_UBUNTU, NO_SUPPORT, USED_UP):
            with self.subTest(reason=reason):
                self.assertEqual(self.hint(reason, "1\n"), NO_USER_NAMESPACES_HINT)

    def test_any_other_message_gets_no_guess(self):
        for reason in (MOUNT, "bwrap: Invalid size", "exit 1", "", "loopback: not bwrap's"):
            with self.subTest(reason=reason):
                hint = self.hint(reason, "1\n")
                if reason.startswith("loopback"):
                    # Without bubblewrap's prefix it is still read as its message.
                    self.assertEqual(hint, APPARMOR_HINT)
                else:
                    self.assertEqual(hint, SETUP_HINT)
                    self.assertNotIn("AppArmor", hint)

    def test_the_words_of_each_hint(self):
        self.assertEqual(
            APPARMOR_HINT,
            "AppArmor blocks it here (kernel.apparmor_restrict_unprivileged_userns is 1) "
            "unless bubblewrap has a profile that allows user namespaces, as on Ubuntu "
            "24.04 and later; add one in /etc/apparmor.d/bwrap, such as "
            "'profile bwrap /usr/bin/bwrap flags=(unconfined) { userns, }', and reload AppArmor",
        )
        self.assertNotIn("AppArmor", NO_USER_NAMESPACES_HINT)
        self.assertNotIn("AppArmor", SETUP_HINT)


LOST = "bwrap: Can't read from privileged_op_socket"
WRITE_LOST = "bwrap: Can't write to privileged_op_socket"


class BwrapReasonTest(unittest.TestCase):
    """The message a failed start-up gives, from bubblewrap's output however it came."""

    def test_one_message_is_given_as_printed(self):
        self.assertEqual(bwrap_reason(MOUNT + "\n", 1), MOUNT)
        self.assertEqual(
            bwrap_reason("cannot keep the agent from sockets\n", 3),
            "cannot keep the agent from sockets",
        )

    def test_the_lost_helper_line_is_passed_over_before_or_after(self):
        for output in (f"{MOUNT}\n{LOST}\n", f"{LOST}\n{MOUNT}\n", f"{WRITE_LOST}\n{MOUNT}"):
            with self.subTest(output=output):
                self.assertEqual(bwrap_reason(output, 1), MOUNT)

    def test_pieces_of_two_messages_written_in_between(self):
        # Each message is written as "bwrap: ", its text, its error and the
        # line end; setuid bubblewrap's two halves write to the same pipe.
        text = MOUNT.removeprefix("bwrap: ")
        lost = LOST.removeprefix("bwrap: ")
        for output in (
            f"{MOUNT}\nbwrap: \n",
            f"{MOUNT}\nbwrap:",
            f"{MOUNT}bwrap: \n{lost}\n",
            f"bwrap: bwrap: {text}\n{lost}\n",
            f"bwrap: {lost}bwrap: \nbwrap: {text}\n",
            f"bwrap: bwrap: {lost}\nbwrap: {text}\n",
        ):
            with self.subTest(output=output):
                self.assertEqual(bwrap_reason(output, 1), MOUNT)

    def test_with_nothing_else_the_lost_helper_or_the_exit_code(self):
        self.assertEqual(bwrap_reason(f"{LOST}\n", 1), LOST)
        self.assertEqual(bwrap_reason(f"bwrap: \n{LOST}\nbwrap:\n", 1), LOST)
        for output in ("", "\n", "bwrap: \n", "bwrap:"):
            with self.subTest(output=output):
                self.assertEqual(bwrap_reason(output, 7), "exit 7")

    def test_a_line_bubblewrap_did_not_print_is_kept_as_it_is(self):
        self.assertEqual(
            bwrap_reason("left capabilities 0000003fffffffff\n", 1),
            "left capabilities 0000003fffffffff",
        )


class StartUpRefusalTest(unittest.TestCase):
    """Through default_sandbox, with a fake bubblewrap printing each message."""

    def refusal(self, message: str, switch: str | None = None) -> str:
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "bwrap"
            fake.write_text(f'#!/bin/sh\necho "{message}" >&2\nexit 1\n', encoding="utf-8")
            fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
            restriction = Path(tmp) / "restrict"
            if switch is not None:
                restriction.write_text(switch, encoding="ascii")
            with (
                mock.patch("tenx.sandbox.which", return_value=str(fake)),
                mock.patch("tenx.sandbox.APPARMOR_RESTRICTION", restriction),
                self.assertRaises(SandboxError) as refused,
            ):
                default_sandbox(platform="linux")
        return str(refused.exception)

    def test_each_kind_ends_with_its_hint(self):
        cases = (
            (UID_MAP, "1\n", APPARMOR_HINT),
            (LOOPBACK, None, REFUSED_RIGHTS_HINT),
            (NO_PERMISSION_UBUNTU, "1\n", NO_USER_NAMESPACES_HINT),
            (MOUNT, "1\n", SETUP_HINT),
        )
        for message, switch, hint in cases:
            with self.subTest(message=message):
                self.assertEqual(
                    self.refusal(message, switch),
                    f"bubblewrap is installed but cannot set up a sandbox here ({message}). {hint}",
                )

    def test_setuid_bubblewraps_second_line_is_passed_over(self):
        lost = "bwrap: Can't read from privileged_op_socket"
        for lines in ((MOUNT, lost), (lost, MOUNT)):
            with self.subTest(lines=lines):
                message = "\n".join(lines)
                self.assertEqual(
                    self.refusal(message, "1\n"),
                    f"bubblewrap is installed but cannot set up a sandbox here ({MOUNT}). "
                    f"{SETUP_HINT}",
                )
        self.assertIn(f"({lost}). {SETUP_HINT}", self.refusal(lost, "1\n"))

    def test_a_bare_prefix_after_the_message_is_passed_over(self):
        self.assertEqual(
            self.refusal(f"{MOUNT}\nbwrap: ", "1\n"),
            f"bubblewrap is installed but cannot set up a sandbox here ({MOUNT}). {SETUP_HINT}",
        )


# Stands in for bubblewrap: the real one, started in a way that makes it
# fail at one step of its set-up, with its own message.
WRAPPER = """#!/bin/sh
[ "$1" = --help ] && exec {bwrap} --help
{start} "$@"
"""


@needs_sandbox
class RealBubblewrapTest(unittest.TestCase):
    """The start-up check with the real bubblewrap failing at a known step."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.bwrap = which("bwrap")

    def refusal(self, start: str) -> str:
        wrapper = self.tmp / "bwrap"
        wrapper.write_text(WRAPPER.format(bwrap=self.bwrap, start=start), encoding="utf-8")
        wrapper.chmod(0o755)
        with self.assertRaises(SandboxError) as refused:
            check(Bubblewrap(str(wrapper)))
        return str(refused.exception)

    def test_a_folder_it_cannot_mount_is_named_and_apparmor_is_not(self):
        missing = self.tmp / "var-tmp"
        missing.symlink_to(self.tmp / "gone")
        refusal = self.refusal(f"exec {self.bwrap} --ro-bind / / --tmpfs {missing}")
        self.assertIn(f"(bwrap: Can't mount tmpfs on /newroot{missing}: No such file", refusal)
        self.assertTrue(refusal.endswith(f". {SETUP_HINT}"))
        self.assertNotIn("AppArmor", refusal)

    def test_no_user_namespace_left_to_make_is_said_so(self):
        # Started in a sandbox that may make no further user namespaces.
        if not disables_userns(self.bwrap):
            self.skipTest("this bubblewrap cannot keep a sandbox from user namespaces")
        refusal = self.refusal(
            f"exec {self.bwrap} --unshare-user --disable-userns --dev-bind / / "
            f"{self.bwrap} --unshare-user"
        )
        self.assertIn("(bwrap: Creating new namespace failed", refusal)
        self.assertTrue(refusal.endswith(f". {NO_USER_NAMESPACES_HINT}"))
        self.assertNotIn("AppArmor", refusal)


if __name__ == "__main__":
    unittest.main()
