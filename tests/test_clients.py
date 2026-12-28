"""Grouping client targets by the client they're for."""
from __future__ import annotations

import pytest

from skystack import clients, layout


@pytest.fixture
def config(tmp_path):
    config = layout.derive({"data_root": str(tmp_path)})
    for group, names in (("Client Data", ["M33 for Jesse Fowl", "M42 for jesse  fowl", "M33 Khalid",
                                          "NGC6888_GaryCarl"]),
                         ("Data", ["M 31", "Rosette Nebula"])):
        for n in names:
            (tmp_path / group / n / "LIGHT").mkdir(parents=True)
    return config


@pytest.mark.parametrize("name,client", [("M42 for Client 1", "Client 1"), ("NGC 7000 FOR  Terry ", "Terry"),
                                         ("M33 Khalid", None), ("For the record", None)])
def test_client_named_in_the_target_name(name, client):
    assert clients.named_client(name) == client


def test_clients_from_names_then_as_set_by_the_owner(config):
    assert clients.client_of(config, "M33 for Jesse Fowl") == "Jesse Fowl"
    assert clients.client_of(config, "M33 Khalid") is None             # not set yet
    assert clients.client_of(config, "M 31") is None                   # SkyShare's own
    clients.set_client(config, "M33 Khalid", "  Khalid ", by="owner")
    assert clients.client_of(config, "M33 Khalid") == "Khalid"
    clients.set_client(config, "M42 for jesse  fowl", None)            # the owner says: nobody's
    assert clients.client_of(config, "M42 for jesse  fowl") is None
    clients.set_client(config, "M42 for jesse  fowl", "Jesse Fowl")
    clients.set_client(config, "M33 Khalid", None)                     # back to unset: nothing stored
    assert "M33 Khalid" not in clients.assigned(config)


def test_groups_match_whatever_the_case_and_keep_the_order(config):
    names = ["NGC6888_GaryCarl", "M42 for jesse  fowl", "M 31", "M33 Khalid", "M33 for Jesse Fowl"]
    clients.set_client(config, "NGC6888_GaryCarl", "Gary Carl")
    clients.set_client(config, "M33 Khalid", "JESSE FOWL")
    groups = clients.groups(config, names)
    assert list(groups) == ["Gary Carl", "jesse fowl"]                 # a tie: the first spelling
    assert groups["jesse fowl"] == ["M42 for jesse  fowl", "M33 Khalid", "M33 for Jesse Fowl"]
    clients.set_client(config, "M33 Khalid", "Jesse Fowl")
    assert "Jesse Fowl" in clients.groups(config, names)               # most targets spell it so


def test_renaming_a_client_and_a_target(config):
    names = ["M33 for Jesse Fowl", "M42 for jesse  fowl", "M33 Khalid"]
    assert clients.rename_client(config, "Jesse Fowl", "J. Fowl", names) == 2
    assert list(clients.groups(config, names)) == ["J. Fowl"]
    clients.forget_target(config, "M33 for Jesse Fowl", "M33 Fowl")    # renamed: stays theirs
    assert clients.assigned(config)["M33 Fowl"] == "J. Fowl" and "M33 for Jesse Fowl" not in clients.assigned(config)
