# Odroid media disk remains optional at boot. Anton's Toshiba 3 TB and its
# private Headscale node moved to Banana Pi on 2026-12-07; they must not be
# activated here after a future NixOS migration. See machines/bananapi-m4/anton-storage.
# /mnt/wd500 retains the migration staging copy and the media downloads.
{
  fileSystems."/mnt/wd500" = {
    device = "/dev/disk/by-uuid/83c5bd3c-2cfa-494e-b0a5-17d3c92d0925";
    fsType = "ext4";
    options = [
      "noatime"
      "nofail"
      "x-systemd.device-timeout=300s"
    ];
  };

  # Transmission downloads to ~/Downloads (modules/media.nix); the data goes to the media disk, never to the eMMC.
  # Without the disk the bind is skipped and transmission does not start (RequiresMountsFor there).
  fileSystems."/home/ultra/Downloads" = {
    device = "/mnt/wd500/torrents";
    fsType = "none";
    options = [
      "bind"
      "nofail"
      "x-systemd.requires-mounts-for=/mnt/wd500"
    ];
  };
}
