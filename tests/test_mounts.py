from backup.mounts import plan_mounts, suggest_mount
from backup.targets import Mount


def volume(name: str, destination: str, *, ro: bool = False) -> Mount:
    return Mount("volume", destination, "", name, ro)


def bind(source: str, destination: str, *, ro: bool = False) -> Mount:
    return Mount("bind", destination, source, None, ro)


def test_volume_matched_by_name() -> None:
    plan = plan_mounts(
        [volume("shop_uploads", "/var/www/uploads")], [volume("shop_uploads", "/sources/uploads", ro=True)], None
    )

    assert plan.problems == ()
    assert [(s.target_path, s.local_path, s.writable) for s in plan.sources] == [
        ("/var/www/uploads", "/sources/uploads", False)
    ]


def test_bind_matched_by_host_path() -> None:
    plan = plan_mounts([bind("/srv/app/data", "/data")], [bind("/srv/app/data", "/sources/app", ro=True)], None)

    assert plan.problems == ()
    assert plan.sources[0].local_path == "/sources/app"


def test_bind_inside_a_mounted_parent_directory() -> None:
    plan = plan_mounts([bind("/srv/app/data/lobby", "/data/runtime")], [bind("/srv/app/data", "/sources")], None)

    assert plan.problems == ()
    assert plan.sources[0].local_path == "/sources/lobby"
    assert plan.sources[0].writable


def test_the_most_specific_parent_wins() -> None:
    plan = plan_mounts(
        [bind("/srv/app/data/lobby", "/data")],
        [bind("/srv", "/all"), bind("/srv/app", "/apps"), bind("/srv/other", "/other")],
        None,
    )

    assert plan.sources[0].local_path == "/apps/data/lobby"


def test_a_sibling_with_the_same_prefix_does_not_match() -> None:
    plan = plan_mounts([bind("/srv/app-data", "/data")], [bind("/srv/app", "/sources")], None)

    assert plan.sources == ()
    assert "doesn't mount" in plan.problems[0]


def test_volume_never_matches_a_bind_and_the_other_way_round() -> None:
    plan = plan_mounts(
        [volume("data", "/data"), bind("/data", "/b")], [bind("/data", "/x"), volume("data", "/y")], None
    )

    assert sorted(s.local_path for s in plan.sources) == ["/x", "/y"]


def test_missing_mount_prints_the_line_to_add() -> None:
    plan = plan_mounts([volume("shop_db", "/var/lib/db"), bind("/srv/app/files", "/files")], [], None)

    assert len(plan.problems) == 2
    assert "- shop_db:/sources/shop_db:ro" in plan.problems[0]
    assert "- /srv/app/files:/sources/files:ro" in plan.problems[1]
    assert "backup.paths" in plan.problems[0]


def test_paths_select_mounts_and_translate_subdirectories() -> None:
    target = [bind("/srv/a", "/data"), bind("/srv/b", "/data/deep/media")]
    own = [bind("/srv/a", "/sources/a", ro=True), bind("/srv/b", "/sources/b", ro=True)]

    plan = plan_mounts(target, own, ["/data/config", "/data/deep/media/photos", "/data"])

    assert [(s.target_path, s.local_path) for s in plan.sources] == [
        ("/data/config", "/sources/a/config"),
        ("/data/deep/media/photos", "/sources/b/photos"),
        ("/data", "/sources/a"),
    ]


def test_paths_only_need_the_mounts_they_use() -> None:
    plan = plan_mounts(
        [volume("db", "/var/lib/db"), volume("cache", "/cache")], [volume("db", "/sources/db")], ["/var/lib/db"]
    )

    assert plan.problems == ()


def test_path_outside_every_mount() -> None:
    plan = plan_mounts([volume("db", "/var/lib/db")], [volume("db", "/sources/db")], ["/etc/app.conf"])

    assert plan.sources == ()
    assert "/etc/app.conf isn't inside a volume or bind mount" in plan.problems[0]


def test_a_path_that_only_shares_a_prefix_is_outside() -> None:
    plan = plan_mounts([volume("db", "/data")], [volume("db", "/sources/db")], ["/database"])

    assert plan.sources == ()


def test_read_only_target_mount_is_not_writable() -> None:
    plan = plan_mounts([volume("db", "/data", ro=True)], [volume("db", "/sources/db")], None)

    assert not plan.sources[0].writable


def test_nothing_to_back_up() -> None:
    assert "nothing to back up" in plan_mounts([], [], None).problems[0]


def test_empty_paths_need_no_mounts() -> None:
    assert plan_mounts([], [], []).problems == ()


def test_suggestions() -> None:
    assert suggest_mount(volume("x", "/x")) == "- x:/sources/x:ro"
    assert suggest_mount(bind("/srv/a/", "/x")) == "- /srv/a/:/sources/a:ro"


def test_a_writable_mount_of_the_same_data_wins() -> None:
    own = [volume("db", "/sources/db", ro=True), volume("db", "/writable/db")]

    plan = plan_mounts([volume("db", "/data")], own, None)

    assert plan.sources[0].local_path == "/writable/db"
    assert plan.sources[0].writable


def test_a_writable_bind_wins_among_equally_specific_ones_but_specific_beats_writable() -> None:
    target = [bind("/srv/app/data", "/data")]

    same = plan_mounts(target, [bind("/srv/app/data", "/sources/ro", ro=True), bind("/srv/app/data", "/w")], None)
    parent = plan_mounts(target, [bind("/srv/app/data", "/sources/ro", ro=True), bind("/srv", "/all")], None)

    assert same.sources[0].local_path == "/w"
    assert parent.sources[0].local_path == "/sources/ro"
