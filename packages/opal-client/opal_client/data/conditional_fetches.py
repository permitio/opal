"""The validators the data updater keeps for the entries it fetches with conditional requests.

An entry whose config has ``conditional_requests`` on is fetched with the validators of its last
fetch (see opal_common.fetcher.conditional). While the data is the same, its source answers 304,
and the policy store is left as it is. That is right only while the store has what was saved with
the validators, so the updater forgets them, or keeps none:

- when the entry is not fetched, or not saved;
- when data is written over the same paths, by the entry or by another;
- when the data of later updates, saved first, is put into what the entry writes;
- when it loads all data sources again, and when an engine restarts: the inline one, or an OPA
  the client refills (OPAL_POLICY_STORE_REHYDRATION_ENABLED);
- when the store's instance id changed: those of every entry saved before;
- after OPAL_DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS, when that is set;
- when MAX_KEPT_FETCHES other entries were used since.

Before it trusts a 304, it also asks the store whether it restarted since: see ``DataUpdater``.
"""

import hashlib
import json
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING

from opal_client.config import opal_client_config
from opal_client.data.dst_path import normalize_data_path

if TYPE_CHECKING:
    from opal_client.data.pending_entries import Write
    from opal_common.fetcher.conditional import CacheValidators
    from opal_common.schemas.data import DataSourceEntry

#: How many entries validators are kept for: those used least recently are forgotten first.
MAX_KEPT_FETCHES = 1024


@dataclass(frozen=True, eq=False)
class KeptFetch:
    """The validators of an entry's last fetch, and what was saved with them."""

    validators: CacheValidators
    #: the hash of the data that was saved, which the report of a 304 gives
    data_hash: str
    #: what saving it wrote over
    write: Write
    #: the policy store's instance id before it was saved, or None for a store that has none
    instance_id: str | None
    #: when it was fetched, by time.monotonic
    fetched_at: float


class ConditionalFetches:
    """The validators of the entries fetched with conditional requests, by entry."""

    def __init__(self) -> None:
        # the entry used least recently first
        self._kept: OrderedDict[str, KeptFetch] = OrderedDict()
        #: How many times all were forgotten. A fetch saved across a clear keeps nothing: the
        #: store may have lost what it saved, or had it replaced.
        self.generation = 0

    def __len__(self) -> int:
        return len(self._kept)

    @staticmethod
    def _key(entry: DataSourceEntry) -> str:
        """Entries share validators when they fetch alike and save to the same path alike.

        So a PUT and a PATCH from one url do not, nor do entries with other configs, as other
        headers may get other data. The key is a hash, so that it holds no credentials. A value
        of the config that is not JSON, such as an enum member of a config model, counts by its
        str().
        """
        text = json.dumps(
            [entry.url, normalize_data_path(entry.dst_path), entry.save_method, entry.config],
            sort_keys=True,
            default=str,
        )
        return hashlib.sha256(text.encode()).hexdigest()

    def get(self, entry: DataSourceEntry) -> KeptFetch | None:
        """What is kept for ``entry``, unless it is older than the max age, which forgets it."""
        key = self._key(entry)
        kept = self._kept.get(key)
        if kept is None:
            return None
        max_age = opal_client_config.DATA_UPDATER_CONDITIONAL_FETCH_MAX_AGE_SECONDS
        if max_age is not None and time.monotonic() - kept.fetched_at >= max_age:
            del self._kept[key]
            return None
        self._kept.move_to_end(key)
        return kept

    def is_current(self, entry: DataSourceEntry, kept: KeptFetch) -> bool:
        """Whether ``kept`` is still what is kept for ``entry``: nothing made it forgotten."""
        return self._kept.get(self._key(entry)) is kept

    def keep(self, entry: DataSourceEntry, kept: KeptFetch) -> None:
        """Keeps ``kept`` for ``entry``, in place of what was kept before."""
        key = self._key(entry)
        self._kept[key] = kept
        self._kept.move_to_end(key)
        if len(self._kept) > MAX_KEPT_FETCHES:
            self._kept.popitem(last=False)

    def forget(self, entry: DataSourceEntry) -> None:
        """Forgets what is kept for ``entry``."""
        if self._kept:
            self._kept.pop(self._key(entry), None)

    def forget_overlapping(self, write: Write) -> None:
        """Forgets what is kept for the entries whose saved data ``write`` writes over."""
        overlapping = [key for key, kept in self._kept.items() if kept.write.overlaps(write)]
        for key in overlapping:
            del self._kept[key]

    def forget_other_instances(self, instance_id: str) -> None:
        """Forgets what was saved while the store had another instance id: it restarted since."""
        stale = [
            key
            for key, kept in self._kept.items()
            if kept.instance_id is not None and kept.instance_id != instance_id
        ]
        for key in stale:
            del self._kept[key]

    def clear(self) -> None:
        """Forgets all, and what is saved meanwhile (see ``generation``)."""
        self._kept.clear()
        self.generation += 1
