#!/usr/bin/env python3
#
# Copyright (C) 2026 Danilo M. <danix@danix.xyz>
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License version 2 as
# published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.
"""End-to-end checks for the post-new hook against a throwaway notmuch
database. Nothing here touches the user's real mail: NOTMUCH_CONFIG points at
a generated maildir under a temp directory.

The properties worth proving are the ones that cannot be unit-tested from
mailrules.py alone:

  - a rule actually tags the mail its query matches, and only that mail
  - the tag:new marker is consumed on success
  - the marker SURVIVES when a rule fails, so a re-run catches up
  - a rule removing a protected tag is skipped whole, and the run continues

Run: ./test_post_new.py    (requires notmuch on PATH)
"""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "post-new"


def files(env, query):
    """How many FILES notmuch holds for the messages matching a query, which
    is not the message count: a message sent to another of the user's own
    accounts is one message with two files."""
    result = subprocess.run(
        ["notmuch", "search", "--output=files", "--", query],
        env=env, capture_output=True, text=True, check=True)
    return len([line for line in result.stdout.splitlines() if line])


def make_message(maildir, name, sender, subject, body="body"):
    path = maildir / "new" / name
    path.write_text(
        f"From: {sender}\n"
        f"To: you@example.org\n"
        f"Subject: {subject}\n"
        f"Message-Id: <{name}@example.org>\n"
        f"Date: Mon, 11 Aug 2026 10:00:00 +0000\n"
        f"\n{body}\n")


def setup_database(tmp):
    """A maildir with three messages, indexed, every message carrying the
    `new` marker the rules key off."""
    maildir = Path(tmp) / "Mail"
    for sub in ("new", "cur", "tmp"):
        (maildir / sub).mkdir(parents=True)

    make_message(maildir, "one", "notifications@example.com", "a notification")
    make_message(maildir, "two", "friend@example.org", "a real message")
    make_message(maildir, "three", "promo@example.net", "an advertisement")

    config = Path(tmp) / "notmuch-config"
    config.write_text(
        f"[database]\npath={maildir}\n\n"
        f"[new]\ntags=new;unread;inbox\n\n"
        f"[user]\nname=Test\nprimary_email=you@example.org\n")

    env = dict(os.environ)
    env["NOTMUCH_CONFIG"] = str(config)
    env["XDG_CONFIG_HOME"] = str(Path(tmp) / "config")
    subprocess.run(["notmuch", "new"], env=env, capture_output=True, check=True)
    return env


def write_rules(env, rules):
    path = Path(env["XDG_CONFIG_HOME"]) / "mailrules" / "rules.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "rules": rules}))


def count(env, query):
    out = subprocess.run(["notmuch", "count", query], env=env,
                         capture_output=True, text=True, check=True)
    return int(out.stdout.strip())


def test_a_rule_tags_only_what_it_matches():
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_database(tmp)
        write_rules(env, [{
            "id": "notify",
            "add": ["notify/forge"],
            "query": "from:notifications@example.com",
        }])
        assert count(env, "tag:new") == 3

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr

        assert count(env, "tag:notify/forge") == 1
        assert count(env, "tag:notify/forge and from:friend@example.org") == 0
        # The marker is consumed, so the next sync's rules see only new mail.
        assert count(env, "tag:new") == 0


def test_stage_order_is_honoured():
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_database(tmp)
        write_rules(env, [
            {"id": "late", "stage": 50, "add": ["second"],
             "query": "tag:first"},
            {"id": "early", "stage": 10, "add": ["first"],
             "query": "from:notifications@example.com"},
        ])
        subprocess.run([str(HOOK)], env=env, capture_output=True, check=True)
        # `late` matches only what `early` tagged, so a wrong order gives 0.
        assert count(env, "tag:second") == 1


def test_a_failing_rule_leaves_the_marker_in_place():
    """The property that makes a re-run safe. An invalid query fails the
    notmuch call, and tag:new must survive so the next run catches up.

    The query has to be one notmuch genuinely rejects, which is a narrower
    set than it looks: notmuch 0.39's parser accepts unbalanced parentheses
    and bare punctuation without complaint, tags nothing, and exits 0. A
    malformed date range is rejected by the date parser and does exit
    non-zero, which is why the fixture uses one.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_database(tmp)
        write_rules(env, [{
            "id": "broken",
            "add": ["x"],
            "query": "date:zzz..zzz",
        }])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 1
        assert count(env, "tag:new") == 3


def test_a_disjunction_stays_inside_its_scope():
    """The parenthesisation guard, end to end. Both senders are already
    indexed and out of tag:new after a first run; a rule that escaped its
    scope would tag them anyway."""
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_database(tmp)
        write_rules(env, [{"id": "noop", "add": ["pass-one"],
                           "query": "from:nobody@example.invalid"}])
        subprocess.run([str(HOOK)], env=env, capture_output=True, check=True)
        assert count(env, "tag:new") == 0

        write_rules(env, [{
            "id": "disjunction",
            "add": ["promo"],
            "query": "from:friend@example.org or from:promo@example.net",
        }])
        subprocess.run([str(HOOK)], env=env, capture_output=True, check=True)
        # Nothing carries tag:new any more, so a correctly scoped rule tags
        # nothing. Unparenthesised, the `or` branch would tag one message.
        assert count(env, "tag:promo") == 0


def test_a_protected_removal_is_skipped_whole_and_the_run_continues():
    """The PROTECTED_REMOVALS guard, end to end.

    Four assertions in one run, because three of them pass against a guard
    that is broken in a different way. A guard that skipped only the removal
    would still apply the rule's adds; a guard that aborted the run would
    starve every later rule; and a guard that aborted before the consumer
    would strand tag:new, so every future sync would refuse the same rule
    again and nothing would ever be tagged after it.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_database(tmp)
        write_rules(env, [
            {"id": "over-reaching", "stage": 10,
             "add": ["archived"], "remove": ["unread", "inbox"],
             "query": "from:notifications@example.com"},
            {"id": "well-behaved", "stage": 20, "add": ["promo"],
             "query": "from:promo@example.net"},
        ])
        assert count(env, "tag:unread") == 3
        assert count(env, "tag:inbox") == 3

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert "over-reaching" in result.stderr, result.stderr

        # 1. the protected tags survive on the message the rule matched
        assert count(env, "tag:unread and from:notifications@example.com") == 1
        assert count(env, "tag:inbox and from:notifications@example.com") == 1
        # 2. the rule is skipped ENTIRELY, so its adds never land either
        assert count(env, "tag:archived") == 0
        # 3. a later, well-behaved rule still runs
        assert count(env, "tag:promo") == 1
        # 4. the marker is still consumed, so the next sync is not stuck
        assert count(env, "tag:new") == 0


def test_an_opted_in_rule_archives_arriving_mail():
    """Item 213: the promo rule removed inbox and was skipped on every sync,
    so arrivals were never even tagged."""
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_database(tmp)
        write_rules(env, [
            {"id": "promo", "stage": 50, "add": ["promo"],
             "remove": ["inbox"], "allow_archive": True,
             "query": "from:promo@example.net"},
        ])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert count(env, "tag:promo") == 1
        assert count(env, "tag:inbox and from:promo@example.net") == 0
        # unread is untouched by an archive
        assert count(env, "tag:unread and from:promo@example.net") == 1
        assert count(env, "tag:inbox") == 2
        assert count(env, "tag:new") == 0


def test_without_the_flag_the_rule_is_skipped_and_the_log_says_how_to_allow_it():
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_database(tmp)
        write_rules(env, [
            {"id": "promo", "stage": 50, "add": ["promo"],
             "remove": ["inbox"], "query": "from:promo@example.net"},
        ])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert count(env, "tag:promo") == 0
        assert "Archive on arrival" in result.stderr, result.stderr


def test_the_flag_never_unlocks_unread():
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_database(tmp)
        write_rules(env, [
            {"id": "greedy", "stage": 50, "add": ["seen"],
             "remove": ["inbox", "unread"], "allow_archive": True,
             "query": "from:promo@example.net"},
        ])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert count(env, "tag:seen") == 0
        assert count(env, "tag:unread") == 3
        assert count(env, "tag:inbox") == 3


def setup_accounts(tmp, sent_config=True, split_index=False, with_spam=False):
    """A maildir laid out as qtmaildir configures it: two accounts, each with
    an Inbox and a Sent folder, one message in each.

    Separate from setup_database() because the sent carve-out is the only
    thing that cares where a file sits. The folder names are the awkward
    ones deliberately: a bracketed, spaced provider folder is what the real
    config carries, and a flat `Sent` is what the other half carries.

    `with_spam` adds each account's spam folder and its `spam` key, for the
    test that a non-arrival folder added later is picked up the same way.
    """
    root = Path(tmp) / "Mail"
    folders = {
        "one": ("acct-one/Inbox", "acct-one/Sent"),
        "two": ("acct-two/[Provider]/Posta inviata",
                "acct-two/[Provider]/Posta inviata"),
    }
    for sub in ("acct-one/Inbox", "acct-one/Sent",
                "acct-two/Inbox", "acct-two/[Provider]/Posta inviata"):
        for part in ("new", "cur", "tmp"):
            (root / sub / part).mkdir(parents=True)
    if with_spam:
        for sub in ("acct-one/Spam", "acct-two/[Provider]/Spam"):
            for part in ("new", "cur", "tmp"):
                (root / sub / part).mkdir(parents=True)

    make_message(root / "acct-one/Inbox", "arrived-one",
                 "friend@example.org", "an arrival")
    make_message(root / "acct-one/Sent", "sent-one",
                 "you@example.org", "something sent")
    make_message(root / "acct-two/Inbox", "arrived-two",
                 "friend@example.org", "another arrival")
    make_message(root / "acct-two/[Provider]/Posta inviata", "sent-two",
                 "you@example.org", "something else sent")

    config = Path(tmp) / "notmuch-config"
    if split_index:
        # The index somewhere else entirely, which is how the developer's own
        # machine runs: `database.path` is then the INDEX directory and no
        # message file is inside it. Anything reading that key as the mail
        # root resolves every path wrongly, and the ordinary layout above
        # cannot show it because both keys return the same string.
        index = Path(tmp) / "index"
        index.mkdir()
        config.write_text(
            f"[database]\npath={index}\nmail_root={root}\n\n"
            f"[new]\ntags=new;unread;inbox\n\n"
            f"[user]\nname=Test\nprimary_email=you@example.org\n")
    else:
        config.write_text(
            f"[database]\npath={root}\n\n"
            f"[new]\ntags=new;unread;inbox\n\n"
            f"[user]\nname=Test\nprimary_email=you@example.org\n")

    env = dict(os.environ)
    env["NOTMUCH_CONFIG"] = str(config)
    env["XDG_CONFIG_HOME"] = str(Path(tmp) / "config")

    if sent_config:
        conf = Path(env["XDG_CONFIG_HOME"]) / "qtmaildir" / "qtmaildir.conf"
        conf.parent.mkdir(parents=True, exist_ok=True)
        conf.write_text(
            "[account.one]\nmaildir = acct-one\nsent = Sent\n"
            + ("spam = Spam\n" if with_spam else "")
            + "[account.two]\nmaildir = acct-two\n"
            "sent = [Provider]/Posta inviata\n"
            + ("spam = [Provider]/Spam\n" if with_spam else ""))

    subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                   check=True)
    return env


def test_sent_mail_does_not_keep_the_inbox_tag():
    """The carve-out. notmuch's new.tags applies `inbox` to every file it
    indexes, including the copy the composer files into a sent folder, so
    mail the user SENT shows up in an inbox view it never arrived in.

    Both accounts are asserted, because the folder shapes differ and a
    reader that mishandles the bracketed, spaced one would still pass on the
    flat `Sent`.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_accounts(tmp)
        write_rules(env, [])
        assert count(env, "tag:inbox") == 4

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr

        # The two sent copies lose it...
        assert count(env, 'tag:inbox and path:"acct-one/Sent/**"') == 0
        assert count(
            env,
            'tag:inbox and path:"acct-two/[Provider]/Posta inviata/**"') == 0
        # ...and the two arrivals keep it. This is the half that fails if the
        # query is unscoped, which is the expensive mistake here.
        assert count(env, "tag:inbox") == 2
        assert count(env, 'tag:inbox and path:"acct-one/Inbox/**"') == 1
        assert count(env, 'tag:inbox and path:"acct-two/Inbox/**"') == 1


def test_a_message_that_was_sent_AND_received_keeps_inbox():
    """Item 166. notmuch deduplicates by Message-ID, so mail the user sends
    to their own other account is ONE message with TWO files: the sender's
    Sent copy and the recipient's Inbox copy.

    The carve-out matches on a file's path but tags the MESSAGE, so matching
    the Sent copy stripped `inbox` from the Inbox copy as well and the mail
    vanished from the account that genuinely received it. The predicate has
    to hold for every file, not for any file.

    The identical `name` is what makes this one message: make_message()
    derives the Message-Id from it.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_accounts(tmp)
        root = Path(tmp) / "Mail"
        make_message(root / "acct-one/Sent", "self-addressed",
                     "you@example.org", "to my other account")
        make_message(root / "acct-two/Inbox", "self-addressed",
                     "you@example.org", "to my other account")
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)
        # One message, two files: the premise of the whole defect.
        assert count(env, "id:self-addressed@example.org") == 1
        assert files(env, "id:self-addressed@example.org") == 2

        write_rules(env, [])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr

        # It arrived, so it keeps `inbox`...
        assert count(env, "tag:inbox and id:self-addressed@example.org") == 1
        # ...and the ordinary sent message, whose only file is in a sent
        # folder, still loses it. Without this half the fix could simply be
        # "never strip anything".
        assert count(env, "tag:inbox and id:sent-one@example.org") == 0


def test_spam_mail_does_not_keep_the_inbox_tag():
    """Spam is not an arrival either. A provider's filter files it into a spam
    folder, notmuch's new.tags still applies `inbox`, and without the carve-out
    it shows up in the Inbox view (item 202)."""
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_accounts(tmp, with_spam=True)
        root = Path(tmp) / "Mail"
        make_message(root / "acct-one/Spam", "spam-one",
                     "spammer@example.net", "cheap stuff")
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)

        write_rules(env, [])
        assert count(env, 'tag:inbox and path:"acct-one/Spam/**"') == 1

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert count(env, 'tag:inbox and path:"acct-one/Spam/**"') == 0
        # The arrival is untouched, which fails if the spam prefix is wrong.
        assert count(env, 'tag:inbox and path:"acct-one/Inbox/**"') == 1


def test_a_message_that_is_spam_AND_arrived_keeps_inbox():
    """The all-files rule, for spam. notmuch deduplicates by Message-ID, so a
    message with one file in a spam folder and one in an inbox DID arrive and
    must keep `inbox` (item 202, same constraint as item 166 for sent)."""
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_accounts(tmp, with_spam=True)
        root = Path(tmp) / "Mail"
        make_message(root / "acct-one/Spam", "spam-and-inbox",
                     "spammer@example.net", "came twice")
        make_message(root / "acct-one/Inbox", "spam-and-inbox",
                     "spammer@example.net", "came twice")
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)
        assert count(env, "id:spam-and-inbox@example.org") == 1
        assert files(env, "id:spam-and-inbox@example.org") == 2

        write_rules(env, [])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert count(env, "tag:inbox and id:spam-and-inbox@example.org") == 1


def test_an_account_without_a_spam_key_contributes_nothing():
    """`spam` is per account. One account names its spam folder; the other
    does not. Mail in the unconfigured account's Spam folder is an arrival by
    the only rule the hook has and keeps `inbox`, which is the empty-path
    guard: a missing key must not fall back to the account maildir, matching
    everything under it."""
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_accounts(tmp, with_spam=True)
        root = Path(tmp) / "Mail"
        make_message(root / "acct-one/Spam", "one-spam",
                     "spammer@example.net", "spam for one")
        make_message(root / "acct-two/[Provider]/Spam", "two-spam",
                     "spammer@example.net", "spam for two")
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)

        # Rewrite the config so only account one carries a spam key.
        conf = Path(env["XDG_CONFIG_HOME"]) / "qtmaildir" / "qtmaildir.conf"
        conf.write_text(
            "[account.one]\nmaildir = acct-one\nsent = Sent\nspam = Spam\n"
            "[account.two]\nmaildir = acct-two\n"
            "sent = [Provider]/Posta inviata\n")

        write_rules(env, [])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert count(env, 'tag:inbox and path:"acct-one/Spam/**"') == 0
        assert count(
            env, 'tag:inbox and path:"acct-two/[Provider]/Spam/**"') == 1


def test_the_carve_out_works_with_the_index_split_from_the_mail():
    """notmuch can hold the Xapian index outside the Maildir, and this user's
    does. `database.path` is then the index directory, so a carve-out reading
    that key as the mail root builds prefixes no message file is under, finds
    every file "outside" the sent folders, and silently stops stripping
    anything.

    The ordinary fixture cannot catch it: with the index inside the mail root
    both keys return the same string and either one passes.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_accounts(tmp, split_index=True)
        write_rules(env, [])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert count(env, 'tag:inbox and path:"acct-one/Sent/**"') == 0
        assert count(env, 'tag:inbox and path:"acct-one/Inbox/**"') == 1


def test_sent_mail_keeps_every_other_tag():
    """Only `inbox` is stripped. `unread` in particular must survive:
    maildir.synchronize_flags is true, so removing it rewrites Maildir
    filenames and reaches the server on the next mbsync.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_accounts(tmp)
        write_rules(env, [])
        subprocess.run([str(HOOK)], env=env, capture_output=True, check=True)
        assert count(env, 'tag:unread and path:"acct-one/Sent/**"') == 1


def test_the_carve_out_only_touches_newly_indexed_mail():
    """Scoped to tag:new like every rule, so the hook never rewrites tags
    across the whole corpus on a sync. A sent message whose `inbox` tag was
    put back by hand stays that way until it is reindexed.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_accounts(tmp)
        write_rules(env, [])
        subprocess.run([str(HOOK)], env=env, capture_output=True, check=True)
        assert count(env, 'tag:inbox and path:"acct-one/Sent/**"') == 0

        subprocess.run(["notmuch", "tag", "+inbox", "--",
                        'path:"acct-one/Sent/**"'], env=env, check=True)
        subprocess.run([str(HOOK)], env=env, capture_output=True, check=True)
        assert count(env, 'tag:inbox and path:"acct-one/Sent/**"') == 1


def test_no_qtmaildir_config_leaves_every_tag_alone():
    """The hook must run on a system with no qtmaildir config: it then
    protects nothing rather than failing the sync, and above all does not
    treat an empty folder list as "every path", which is what an empty
    notmuch query means.
    """
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_accounts(tmp, sent_config=False)
        write_rules(env, [])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert count(env, "tag:inbox") == 4


def setup_move(tmp):
    """Two accounts with spam folders, one also with a trash folder, and
    mail from a spammer in both inboxes beside one real message.

    Account two names no trash folder on purpose: a trash rule must leave its
    mail alone rather than invent one.
    """
    root = Path(tmp) / "Mail"
    for sub in ("acct-one/Inbox", "acct-one/Spam", "acct-one/Trash",
                "acct-two/Inbox", "acct-two/[Provider]/Spam"):
        for part in ("new", "cur", "tmp"):
            (root / sub / part).mkdir(parents=True)

    make_message(root / "acct-one/Inbox", "junk-one",
                 "spammer@example.net", "buy now")
    make_message(root / "acct-one/Inbox", "keep-one",
                 "friend@example.org", "hello")
    make_message(root / "acct-two/Inbox", "junk-two",
                 "spammer@example.net", "buy again")

    config = Path(tmp) / "notmuch-config"
    config.write_text(
        f"[database]\npath={root}\n\n"
        f"[new]\ntags=new;unread;inbox\n\n"
        f"[user]\nname=Test\nprimary_email=you@example.org\n")

    env = dict(os.environ)
    env["NOTMUCH_CONFIG"] = str(config)
    env["XDG_CONFIG_HOME"] = str(Path(tmp) / "config")

    conf = Path(env["XDG_CONFIG_HOME"]) / "qtmaildir" / "qtmaildir.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(
        "[account.one]\nmaildir = acct-one\nspam = Spam\ntrash = Trash\n"
        "[account.two]\nmaildir = acct-two\nspam = [Provider]/Spam\n")

    subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                   check=True)
    return env, root


SPAM_RULE = {"id": "junk", "query": "from:spammer@example.net",
             "move": "spam"}


def names(folder):
    return sorted(p.name for p in folder.iterdir())


def test_the_hook_can_move_when_notmuch_new_itself_runs_it():
    """The design's one unverified assumption: that `notmuch new --no-hooks`
    can run INSIDE post-new, because the outer `notmuch new` has released the
    write lock by the time it calls the hook. Every other test runs the hook
    directly and cannot see this. If it fails, stop: the fallback (moving from
    mailsync.sh instead) is a design change for the user."""
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        write_rules(env, [SPAM_RULE])

        hooks = root / ".notmuch" / "hooks"
        hooks.mkdir(parents=True)
        os.symlink(HOOK, hooks / "post-new")

        make_message(root / "acct-one/Inbox", "junk-three",
                     "spammer@example.net", "and again")
        result = subprocess.run(["notmuch", "new"], env=env,
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr

        assert count(env, "tag:spam") == 3, result.stderr
        assert count(env, "tag:new") == 0
        assert names(root / "acct-one/Inbox/new") == ["keep-one"]


def test_a_move_rule_puts_spam_in_each_accounts_own_spam_folder():
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        write_rules(env, [SPAM_RULE])

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr

        # The files moved, each into ITS account's folder, under fresh names
        # in cur/ carrying a flags suffix.
        assert names(root / "acct-one/Inbox/new") == ["keep-one"]
        assert names(root / "acct-two/Inbox/new") == []
        one = names(root / "acct-one/Spam/cur")
        two = names(root / "acct-two/[Provider]/Spam/cur")
        assert len(one) == 1 and len(two) == 1, (one, two)
        assert one[0] != "junk-one" and one[0].endswith(":2,")

        # notmuch followed the rename and kept the message, not a fresh copy.
        assert files(env, 'path:"acct-one/Spam/**"') == 1
        assert files(env, 'path:"acct-two/[Provider]/Spam/**"') == 1
        assert files(env, 'path:"acct-one/Inbox/**"') == 1

        assert count(env, "tag:spam") == 2
        assert count(env, "tag:spam and tag:inbox") == 0
        # unread is the protection that reaches the server; it stays.
        assert count(env, "tag:spam and tag:unread") == 2
        # Account-relative, the format Restore reads.
        assert count(env, 'tag:"moved-from:Inbox"') == 2
        assert count(env, "tag:new") == 0
        assert count(env, "id:keep-one@example.org and tag:inbox") == 1


def test_a_trash_rule_skips_an_account_with_no_trash_folder():
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        write_rules(env, [dict(SPAM_RULE, move="trash")])

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr

        assert len(names(root / "acct-one/Trash/cur")) == 1
        assert count(env, "id:junk-one@example.org and tag:deleted") == 1
        assert count(env, "id:junk-one@example.org and tag:spam") == 0

        assert names(root / "acct-two/Inbox/new") == ["junk-two"]
        assert count(env, "id:junk-two@example.org and tag:inbox") == 1
        assert count(env, "id:junk-two@example.org and tag:deleted") == 0
        assert "not moved" in result.stderr


def test_the_first_move_rule_in_stage_order_wins():
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        write_rules(env, [
            dict(SPAM_RULE, id="late", stage=50),
            dict(SPAM_RULE, id="early", stage=10, move="trash"),
        ])

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr

        assert len(names(root / "acct-one/Trash/cur")) == 1
        assert names(root / "acct-one/Spam/cur") == []
        assert "claimed" in result.stderr


def test_a_message_with_two_files_is_not_moved():
    """Item 166's shape: one Message-ID, a file in each account. One message
    cannot carry two origins, so it is left where it is and logged."""
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        shutil.copy(root / "acct-one/Inbox/new/junk-one",
                    root / "acct-two/Inbox/new/junk-one-copy")
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)
        write_rules(env, [SPAM_RULE])

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr

        assert "junk-one" in names(root / "acct-one/Inbox/new")
        assert "junk-one-copy" in names(root / "acct-two/Inbox/new")
        assert count(env, "id:junk-one@example.org and tag:spam") == 0
        assert "2 files" in result.stderr


def test_a_file_already_in_the_spam_folder_is_tagged_not_renamed():
    """Mail a provider filed itself, and the retry after a run whose rename
    succeeded and whose tagging failed. Tagged, with no origin to record."""
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        make_message(root / "acct-one/Spam", "already",
                     "spammer@example.net", "filed by the provider")
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)
        write_rules(env, [SPAM_RULE])

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr

        assert names(root / "acct-one/Spam/new") == ["already"]
        assert count(env, "id:already@example.org and tag:spam") == 1
        assert count(env, "id:already@example.org and tag:inbox") == 0
        tags = subprocess.run(
            ["notmuch", "search", "--output=tags", "id:already@example.org"],
            env=env, capture_output=True, text=True, check=True).stdout
        assert "moved-from:" not in tags, tags


def test_a_rule_skipped_for_a_protected_removal_moves_nothing():
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        write_rules(env, [dict(SPAM_RULE, remove=["unread"])])

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert names(root / "acct-one/Spam/cur") == []


def test_a_nested_account_without_the_role_is_not_moved_into_its_parent():
    """An account whose maildir sits inside another's must resolve to itself.
    If it has no trash folder its mail stays put; falling through to the
    enclosing account would move it into ANOTHER account's folder, which
    mbsync then carries to that account's server."""
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        nested = root / "acct-one/lists/Inbox"
        for part in ("new", "cur", "tmp"):
            (nested / part).mkdir(parents=True)
        make_message(nested, "junk-nested", "spammer@example.net", "list spam")
        conf = Path(env["XDG_CONFIG_HOME"]) / "qtmaildir" / "qtmaildir.conf"
        conf.write_text(conf.read_text()
                        + "[account.lists]\nmaildir = acct-one/lists\n")
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)
        write_rules(env, [dict(SPAM_RULE, move="trash")])

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert names(nested / "new") == ["junk-nested"]
        assert count(env, "id:junk-nested@example.org and tag:deleted") == 0
        # The enclosing account's own mail still moves.
        assert len(names(root / "acct-one/Trash/cur")) == 1


def test_a_moved_file_keeps_its_flags_and_loses_its_uid():
    """mbsync delivers read mail into cur/ as `<name>,U=<n>:2,<flags>`. The
    flags must survive (losing S marks it unread on the server) and the UID
    must not (item 162's duplicate-UID error)."""
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        (root / "acct-one/Inbox/cur/junk-read,U=7:2,FS").write_text(
            "From: spammer@example.net\nTo: you@example.org\n"
            "Subject: already read\nMessage-Id: <junk-read@example.org>\n"
            "Date: Mon, 11 Aug 2026 10:00:00 +0000\n\nbody\n")
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)
        write_rules(env, [SPAM_RULE])

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        moved = names(root / "acct-one/Spam/cur")
        assert len(moved) == 2, moved
        assert sum(1 for n in moved if n.endswith(":2,FS")) == 1, moved
        assert not any(",U=" in n for n in moved), moved


def test_a_message_id_holding_a_quote_still_moves():
    """notmuch has no backslash escape inside a quoted term; a quote is
    DOUBLED. A backslash-escaped id matches nothing, and the message was
    logged as having 0 files and left in the inbox."""
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        make_message(root / "acct-one/Inbox", 'q"uote',
                     "spammer@example.net", "quoted id")
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)
        write_rules(env, [SPAM_RULE])

        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert names(root / "acct-one/Inbox/new") == ["keep-one"], result.stderr
        assert len(names(root / "acct-one/Spam/cur")) == 2


# The classifier (item 219). Two vocabularies that share no token, so a
# wordlist trained on a few of each scores an unseen member of either class
# with certainty and the assertions do not ride on bogofilter's thresholds.
SPAM_BODY = "pacco consegna clicca qui pagamento tracciamento spedizione"
HAM_BODY = "see you at the restaurant tonight with the kids and grandma"


def queue(env, name, role):
    """What `mailctl act` leaves behind once the user has confirmed."""
    subprocess.run(["notmuch", "tag", f"+queue/{role}", "-inbox", "--",
                    f"id:{name}@example.org"], env=env, check=True)


def run_hook(env):
    return subprocess.run([str(HOOK)], env=env, capture_output=True, text=True)


def test_queued_mail_moves_without_a_rules_file():
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        subprocess.run(["notmuch", "tag", "-new", "--", "*"], env=env,
                       check=True)
        queue(env, "junk-one", "trash")
        queue(env, "junk-two", "spam")
        # An origin left by an earlier trip must not survive beside this one.
        subprocess.run(["notmuch", "tag", "+moved-from:Old", "--",
                        "id:junk-one@example.org"], env=env, check=True)

        result = run_hook(env)
        assert result.returncode == 0, result.stderr

        assert len(names(root / "acct-one/Trash/cur")) == 1
        assert len(names(root / "acct-two/[Provider]/Spam/cur")) == 1
        for name, tag in (("junk-one", "deleted"), ("junk-two", "spam")):
            assert count(env, f"id:{name}@example.org and tag:{tag} and "
                              f'tag:"moved-from:Inbox"') == 1, name
        assert count(env, 'tag:"moved-from:Old"') == 0
        assert count(env, "tag:queue/trash or tag:queue/spam") == 0
        assert count(env, "(tag:deleted or tag:spam) and "
                          "(tag:unread or tag:inbox)") == 0
        # Nothing else moved or changed.
        assert names(root / "acct-one/Inbox/new") == ["keep-one"]
        assert count(env, "id:keep-one@example.org and tag:unread "
                          "and tag:inbox") == 1


def test_queued_mail_that_cannot_move_returns_to_the_inbox():
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        queue(env, "junk-two", "trash")      # acct-two has no trash folder

        result = run_hook(env)
        assert result.returncode == 0, result.stderr

        assert "junk-two" in names(root / "acct-two/Inbox/new")
        assert count(env, "id:junk-two@example.org and tag:inbox and "
                          "tag:unread and not tag:queue/trash") == 1
        assert "back to the inbox" in result.stderr


def test_a_failed_index_update_keeps_the_mail_queued_for_a_retry():
    with tempfile.TemporaryDirectory() as tmp:
        env, root = setup_move(tmp)
        queue(env, "junk-one", "trash")
        real = shutil.which("notmuch")
        stub = Path(tmp) / "bin" / "notmuch"
        stub.parent.mkdir()
        stub.write_text(f'#!/bin/sh\n[ "$1" = new ] && exit 1\n'
                        f'exec {real} "$@"\n')
        stub.chmod(0o755)

        broken = dict(env, PATH=f"{stub.parent}:{env['PATH']}")
        assert run_hook(broken).returncode == 1
        assert count(env, "tag:queue/trash") == 1

        # A sync always indexes before it runs the hook, which is what finds
        # the file under its new name.
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)
        assert run_hook(env).returncode == 0
        assert count(env, "id:junk-one@example.org and tag:deleted and "
                          "not tag:queue/trash") == 1
        assert len(names(root / "acct-one/Trash/cur")) == 1


def setup_classifier(tmp, trained=True):
    """A database with one spammy and one ordinary message waiting under
    tag:new, and, when `trained`, a wordlist built from a separate corpus
    the index never sees."""
    maildir = Path(tmp) / "Mail"
    for sub in ("new", "cur", "tmp"):
        (maildir / sub).mkdir(parents=True)
    make_message(maildir, "fake", "Courier <x@abc.example.net>",
                 "il tuo pacco in consegna", SPAM_BODY)
    make_message(maildir, "real", "friend@example.org", "dinner", HAM_BODY)

    config = Path(tmp) / "notmuch-config"
    config.write_text(
        f"[database]\npath={maildir}\n\n"
        f"[new]\ntags=new;unread;inbox\n\n"
        f"[user]\nname=Test\nprimary_email=you@example.org\n")
    env = dict(os.environ)
    env["NOTMUCH_CONFIG"] = str(config)
    env["XDG_CONFIG_HOME"] = str(Path(tmp) / "config")
    env["BOGOFILTER_DIR"] = str(Path(tmp) / "bogofilter")
    subprocess.run(["notmuch", "new"], env=env, capture_output=True, check=True)

    if trained:
        corpus = Path(tmp) / "corpus"
        corpus.mkdir()
        for flag, body in (("-s", SPAM_BODY), ("-n", HAM_BODY)):
            for i in range(3):
                path = corpus / f"{flag}{i}"
                path.write_text(f"From: a{i}@example.org\nSubject: x\n\n{body}\n")
                subprocess.run(["bogofilter", "-d", env["BOGOFILTER_DIR"], flag,
                                "-B", str(path)], check=True)
    return env


def test_the_classifier_tags_spam_and_leaves_ordinary_mail_alone():
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_classifier(tmp)
        write_rules(env, [])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert count(env, "tag:bogo/spam") == 1
        assert count(env, "tag:bogo/spam and from:x@abc.example.net") == 1
        assert count(env, "tag:bogo/unsure") == 0
        # A verdict, not a decision: nothing else about the mail moves.
        assert count(env, "tag:spam") == 0
        assert count(env, "tag:inbox and tag:unread") == 2
        assert count(env, "tag:new") == 0


def test_a_rule_can_act_on_the_verdict():
    """Scoring runs before the rules, so policy stays in the rules file."""
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_classifier(tmp)
        write_rules(env, [{"id": "bogo", "stage": 10, "add": ["spam"],
                           "query": "tag:bogo/spam"}])
        subprocess.run([str(HOOK)], env=env, capture_output=True, check=True)
        assert count(env, "tag:spam") == 1
        assert count(env, "tag:spam and from:friend@example.org") == 0


def test_no_wordlist_means_no_verdict_and_the_rules_still_run():
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_classifier(tmp, trained=False)
        write_rules(env, [{"id": "notify", "add": ["seen"],
                           "query": "from:friend@example.org"}])
        result = subprocess.run([str(HOOK)], env=env, capture_output=True,
                                text=True)
        assert result.returncode == 0, result.stderr
        assert count(env, "tag:seen") == 1
        assert count(env, "tag:bogo/spam or tag:bogo/unsure") == 0
        assert count(env, "tag:new") == 0
        # bogofilter creates its directory when asked to score without one;
        # the hook must not leave that behind.
        assert not Path(env["BOGOFILTER_DIR"]).exists()


def test_training_builds_the_wordlist_from_the_spam_tag():
    """bogo-train reads the truth from tags, so a corrected tag is what the
    next training learns from."""
    with tempfile.TemporaryDirectory() as tmp:
        env = setup_classifier(tmp, trained=False)
        maildir = Path(tmp) / "Mail"
        for i in range(3):
            make_message(maildir, f"s{i}", f"s{i}@example.net", "pacco",
                         SPAM_BODY)
            make_message(maildir, f"h{i}", f"h{i}@example.org", "hello",
                         HAM_BODY)
        subprocess.run(["notmuch", "new"], env=env, capture_output=True,
                       check=True)
        subprocess.run(["notmuch", "tag", "+spam", "--",
                        "id:s0@example.org or id:s1@example.org"
                        " or id:s2@example.org"], env=env, check=True)
        # The two fixture messages stay under tag:new and must not be learnt.
        subprocess.run(["notmuch", "tag", "-new", "--",
                        "tag:new and not id:fake@example.org"
                        " and not id:real@example.org"], env=env, check=True)

        result = subprocess.run([str(HOOK.parent / "bogo-train")], env=env,
                                capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        assert "spam 3, ham 3" in result.stdout, result.stdout

        write_rules(env, [])
        subprocess.run([str(HOOK)], env=env, capture_output=True, check=True)
        assert count(env, "tag:bogo/spam") == 1
        assert count(env, "tag:bogo/spam and id:fake@example.org") == 1


def run_all():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"ok  {name}")


if __name__ == "__main__":
    run_all()
    print("\nall passed")
