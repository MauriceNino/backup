from backup.docker.convert import own_container_ids, target_from_inspect, target_from_summary
from backup.targets import Mount

ID = "a" * 64

MOUNTS = [
    {
        "Type": "volume",
        "Name": "shop_uploads",
        "Source": "/var/lib/docker/volumes/shop_uploads/_data",
        "Destination": "/up",
        "RW": True,
    },
    {"Type": "bind", "Source": "/srv/data", "Destination": "/data", "RW": False},
    {"Type": "tmpfs", "Destination": "/tmp"},  # noqa: S108
]
LABELS = {
    "backup.enable": "true",
    "com.docker.compose.project": "shop",
    "com.docker.compose.service": "web",
}


def test_inspect() -> None:
    target = target_from_inspect(
        {"Id": ID, "Name": "/shop-web-1", "Config": {"Labels": LABELS}, "State": {"Running": True}, "Mounts": MOUNTS}
    )

    assert target.name == "shop-web-1"
    assert target.running
    assert target.default_job_name == "shop-web"
    assert target.mounts == (
        Mount("bind", "/data", "/srv/data", None, True),
        Mount("volume", "/up", "", "shop_uploads", False),
    )


def test_summary() -> None:
    target = target_from_summary(
        {"Id": ID, "Names": ["/shop-web-1"], "Labels": LABELS, "State": "exited", "Mounts": MOUNTS}
    )

    assert not target.running
    assert target.name == "shop-web-1"
    assert len(target.mounts) == 2


def test_without_compose_the_job_is_named_after_the_container() -> None:
    target = target_from_inspect({"Id": ID, "Name": "/legacy", "Config": {"Labels": None}, "State": {}, "Mounts": None})

    assert target.default_job_name == "legacy"
    assert target.mounts == ()


def test_own_id_from_mountinfo() -> None:
    mountinfo = (
        f"1 2 0:3 /var/lib/docker/containers/{ID}/resolv.conf /etc/resolv.conf rw - ext4 /dev/sda1 rw\n"
        f"1 2 0:3 /var/lib/docker/containers/{ID}/hostname /etc/hostname rw - ext4 /dev/sda1 rw\n"
    )

    assert own_container_ids(mountinfo, "abcdef123456") == [ID, "abcdef123456"]


def test_own_id_falls_back_to_the_hostname() -> None:
    assert own_container_ids("nothing here", "abcdef123456") == ["abcdef123456"]
    assert own_container_ids("", "") == []
