"""Shared ROW / RowUpgradeRename filename cases. Keep both test copies in sync."""

SPECS = ("2026.BD100.2160p", "2026.2160p.BD100", "2026.BD-50.2160p", "2026.BD66.2160p",
         "2026.BD25.2160p", "BD100.2160p.2026", "2160p.BD100.2026", "2026.2160p.3840x2160")
DIMENSIONS = ("2026.3840x2160", "2026.3840×2160", "2026.3840 X 2160", "3840×2160.2026",
              "2026.1920x1080", "2026.1920×1080")
SEGMENTS = ("Disc.2", "Disk-01", "DISC_II", "disc two", "Disc2of2", "CD1", "CD2", "dvd_2",
            "Part.II", "Pt-1", "Chapter_02", "Vol.2", "2 of 2", "Side-B", "下集", "上半部",
            "第2碟", "第二部", "下篇", "第2盤", "续集", "續作", "Sequel")


def cases():
    for spec in (*SPECS, *DIMENSIONS):
        yield spec, None
    for marker in SEGMENTS:
        yield f"{marker}.2026.BD100.2160p", "identity"
        yield f"2026.{marker}.2160p.BD100", "identity"
        yield f"2026.2160p.BD100.{marker}", "identity"
    for mixed, reason in (("2012.BD100.2160p.Disc.2", "movie_year"),
                          ("2026.BD100.3840×2160.2012Remux.下集", "movie_year"),
                          ("2026.1920×1080.2012", "movie_year"),
                          ("2026.3840x2160.Disc-2.[tmdb.555]", "movie_tmdb"),
                          ("2026.2160p.BD100.S01E01", "identity"),
                          ("2026.2160p.BD100.Sample01", "identity")):
        yield mixed, reason
