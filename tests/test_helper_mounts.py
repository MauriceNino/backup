from backup.docker.client import _data_mounts  # pyright: ignore[reportPrivateUsage]

INSPECT = {
    "Id": "a" * 64,
    "Name": "/app",
    "Mounts": [
        {"Type": "volume", "Name": "app_data", "Destination": "/config", "RW": True},
        {"Type": "bind", "Source": "/srv/media", "Destination": "/media", "RW": False, "Propagation": "rslave"},
        {"Type": "volume", "Name": "app_cache", "Destination": "/cache", "RW": True},
    ],
    "HostConfig": {"Mounts": [{"Type": "volume", "Target": "/config/", "VolumeOptions": {"Subpath": "app/conf"}}]},
}


def test_the_mounts_keep_their_definition_below_the_data_folder_read_only() -> None:
    assert _data_mounts(INSPECT, writable=False) == [
        {
            "Target": "/backup-data/cache",
            "Source": "app_cache",
            "Type": "volume",
            "ReadOnly": True,
            "VolumeOptions": {"NoCopy": True},
        },
        {
            "Target": "/backup-data/config",
            "Source": "app_data",
            "Type": "volume",
            "ReadOnly": True,
            "VolumeOptions": {"NoCopy": True, "Subpath": "app/conf"},
        },
        {
            "Target": "/backup-data/media",
            "Source": "/srv/media",
            "Type": "bind",
            "ReadOnly": True,
            "BindOptions": {"Propagation": "rslave"},
        },
    ]


def test_a_restore_can_write_to_what_the_container_can_write_to() -> None:
    data = _data_mounts(INSPECT, writable=True)

    assert [mount["ReadOnly"] for mount in data] == [False, False, True]
