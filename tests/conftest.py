from types import SimpleNamespace
from uuid import UUID

import pytest

from regulator.clock import VirtualClock
from regulator.disclosure import Reader
from regulator.folding import Branch
from regulator.library import Library
from regulator.storage.database import Database


@pytest.fixture
def lab(tmp_path):
    with Database(tmp_path) as db:
        clock = VirtualClock()
        lib = Library(db, clock)
        branch = Branch(UUID(int=44), "engineering", "release", "agent", "primary")
        epoch = lib.fold.register(branch)
        reader = Reader(lib, branch.profile)
        yield SimpleNamespace(db=db, clock=clock, lib=lib, b=branch, epoch=epoch, reader=reader)
        reader.close()
