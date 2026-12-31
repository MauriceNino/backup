from backup.mounts import plan_mounts, suggest_mount
from backup.targets import Mount


def volume(name: str, destination: str, *, ro: bool = False) -> Mount:
    return Mount("volume", destination, "", name, ro)


def test_a_subpath_is_found_inside_the_whole_volume() -> None:
    target = [Mount("volume", "/app", "", "data", False, "sites/web")]

    plan = plan_mounts(target, [volume("data", "/sources/data")], ["/app/uploads"])

    assert plan.problems == ()
    assert plan.sources[0].local_path == "/sources/data/sites/web/uploads"


def test_another_folder_of_the_volume_is_not_the_data() -> None:
    target = [Mount("volume", "/app", "", "data", False, "web")]
    own = [Mount("volume", "/sources/db", "", "data", True, "db")]

    plan = plan_mounts(target, own, None)

    assert plan.sources == ()
    assert "which the backup container doesn't mount" in plan.problems[0]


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


class TestHelperContainer:
    """Data that the backup container doesn't mount is read in a helper container with the mounts of the target."""

    def test_missing_mounts_are_read_through_the_helper_at_the_paths_of_the_target(self) -> None:
        target = [volume("shop_db", "/var/lib/db"), bind("/srv/app/files", "/files", ro=True)]

        plan = plan_mounts(target, [], None, helper="abc")

        assert plan.problems == ()
        assert plan.helper == "abc"
        assert [(s.target_path, s.local_path, s.writable) for s in plan.sources] == [
            ("/var/lib/db", "/var/lib/db", True),
            ("/files", "/files", False),
        ]
        assert [s.target_read_only for s in plan.sources] == [False, True]

    def test_backup_paths_still_limit_what_is_read(self) -> None:
        plan = plan_mounts([volume("db", "/data")], [], ["/data/media"], helper="abc")

        assert [(s.target_path, s.local_path) for s in plan.sources] == [("/data/media", "/data/media")]

    def test_nothing_is_changed_when_the_backup_container_mounts_all_of_the_data(self) -> None:
        plan = plan_mounts([volume("db", "/data")], [volume("db", "/sources/db", ro=True)], None, helper="abc")

        assert plan.helper is None
        assert plan.sources[0].local_path == "/sources/db"

    def test_one_missing_mount_sends_all_of_the_data_through_the_helper(self) -> None:
        target = [volume("a", "/a"), volume("b", "/b")]

        plan = plan_mounts(target, [volume("a", "/sources/a", ro=True)], None, helper="abc")

        assert plan.helper == "abc"
        assert [s.local_path for s in plan.sources] == ["/a", "/b"]

    def test_without_a_helper_a_missing_mount_is_a_problem(self) -> None:
        plan = plan_mounts([volume("db", "/data")], [], None)

        assert plan.helper is None
        assert "- db:/sources/db:ro" in plan.problems[0]

    def test_problems_with_the_paths_stay_problems(self) -> None:
        plan = plan_mounts([volume("db", "/data")], [], ["/elsewhere"], helper="abc")

        assert "isn't inside a volume or bind mount" in plan.problems[0]

    def test_a_mount_of_the_backup_container_at_the_same_place_for_other_data_is_a_problem(self) -> None:
        own = [volume("backup_cache", "/cache")]

        plan = plan_mounts([volume("app_cache", "/cache"), volume("db", "/data")], own, None, helper="abc")

        assert plan.sources == ()
        assert plan.helper is None
        assert "/cache is also a mount of the backup container" in plan.problems[0]
        assert "- app_cache:/sources/app_cache:ro" in plan.problems[0]

    def test_a_mount_inside_one_of_the_backup_container_is_a_problem_too(self) -> None:
        plan = plan_mounts([volume("app", "/state/app")], [volume("backup_state", "/state")], None, helper="abc")

        assert "/state/app is also a mount of the backup container" in plan.problems[0]

    def test_the_same_data_at_the_same_place_is_no_clash(self) -> None:
        socket = bind("/var/run/docker.sock", "/var/run/docker.sock", ro=True)

        plan = plan_mounts([socket, volume("db", "/data")], [socket], None, helper="abc")

        assert plan.problems == ()
        assert plan.helper == "abc"
