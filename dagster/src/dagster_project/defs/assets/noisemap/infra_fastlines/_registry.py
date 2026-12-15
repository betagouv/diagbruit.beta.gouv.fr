from dataclasses import dataclass, field


@dataclass(frozen=True)
class FastlineFile:
    """One shapefile inside a fastline Box folder, classified explicitly.

    Used for networks whose shapefiles don't carry the standard classification
    columns, so each file's type is specified here (mirrors AggloFile) instead
    of being read from source columns.
    """

    name: str
    typesource: str = ""  # "F" | "R" | ... → kind
    cbstype: str = ""  # "A" | "C" → acoustic_noisemap_kind
    indicetype: str = ""  # "LD" | "LN" → acoustic_time_range


@dataclass(frozen=True)
class FastlineTerritory:
    """One CBS infra-fastlines dept ingestion config.

    Source: Box folder → S3 → raw_noisemap.

    Two ingestion modes:
    - `is_infra=True`: the shapefiles carry the standard columns, so they go
      through the `rename_fastline` column mapping (typesource/cbstype/... read
      from source). No per-file config needed.
    - default (`is_infra=False`): the shapefiles lack those columns, so each one
      must be listed in `files` with its type (like agglo) and `db_value_from`
      must name the source column holding the dB value.
    """

    dept: str  # "033", "044", ...
    campaign: str  # value used in S3 path partition campaign={campaign}
    box_folder_id: str  # Box folder ID containing the .shp files
    is_infra: bool = False
    db_value_from: str = ""  # source column mapped onto acoustic_db_value (per-file mode)
    label_from: str = ""  # source column mapped onto label (per-file mode); empty → blank label
    files: list[FastlineFile] = field(default_factory=list)

    def __post_init__(self):
        if self.is_infra:
            return
        if not self.files:
            raise ValueError(
                f"FastlineTerritory(dept={self.dept}): per-file mode requires a non-empty "
                f"`files` list (or set is_infra=True to use the column mapping)"
            )
        if not self.db_value_from:
            raise ValueError(
                f"FastlineTerritory(dept={self.dept}): per-file mode requires `db_value_from` "
                f"(or set is_infra=True to use the column mapping)"
            )


FASTLINE_TERRITORIES: list[FastlineTerritory] = [
    FastlineTerritory(
        dept="033",
        campaign="2022",
        box_folder_id="380068036799",
        is_infra=True,
    ),
    FastlineTerritory(
        dept="044",
        campaign="2022",
        box_folder_id="380219303992",
        is_infra=True,
    ),
    FastlineTerritory(
        dept="013",
        campaign="2022",
        box_folder_id="411789800667",
        db_value_from="category",
        label_from="nomroute",
        files=[
            FastlineFile("N_BRUIT_ZBR_INFRA_ROUTE_A_LN_013.shp", "R", "A", "LN"),
            FastlineFile("N_BRUIT_ZBR_INFRA_ROUTE_A_LD_013.shp", "R", "A", "LD"),
        ],
    ),
    FastlineTerritory(
        dept="053",
        campaign="2022",
        box_folder_id="398012435954",
        db_value_from="category",
        label_from="nomroute",
        files=[
            FastlineFile("N_BRUIT_ZBR_INFRA_ROUTE_A_LN.shp", "R", "A", "LN"),
            FastlineFile("N_BRUIT_ZBR_INFRA_ROUTE_A_LD.shp", "R", "A", "LD"),
        ],
    ),
    FastlineTerritory(
        dept="067",
        campaign="2022",
        box_folder_id="397866124269",
        db_value_from="category",
        files=[
            FastlineFile("N_BRUIT_ZBR_A_LN_067.shp", "R", "A", "LN"),
            FastlineFile("N_BRUIT_ZBR_A_LD_067.shp", "R", "A", "LD"),
        ],
    ),
    FastlineTerritory(
        dept="049",
        campaign="2022",
        box_folder_id="410536883557",
        db_value_from="category",
        label_from="nomroute",
        files=[
            FastlineFile("N_BRUIT_ZBR_INFRA_ROUTE_A_LN_049.shp", "R", "A", "LN"),
            FastlineFile("N_BRUIT_ZBR_INFRA_ROUTE_A_LD_049.shp", "R", "A", "LD"),
        ],
    ),
    FastlineTerritory(
        dept="072",
        campaign="2022",
        box_folder_id="410240531997",
        db_value_from="category",
        label_from="nomroute",
        files=[
            FastlineFile("N_BRUIT_ZBR_INFRA_ROUTE_A_LN_072.shp", "R", "A", "LN"),
            FastlineFile("N_BRUIT_ZBR_INFRA_ROUTE_A_LD_072.shp", "R", "A", "LD"),
        ],
    ),
    FastlineTerritory(
        dept="085",
        campaign="2022",
        box_folder_id="397648208565",
        db_value_from="category",
        label_from="nomroute",
        files=[
            FastlineFile("N_BRUIT_ZBR_INFRA_A_LN_085.shp", "R", "A", "LN"),
            FastlineFile("N_BRUIT_ZBR_INFRA_A_LD_085.shp", "R", "A", "LD"),
        ],
    ),
    FastlineTerritory(
        dept="090",
        campaign="2022",
        box_folder_id="418325855963",
        db_value_from="category",
        label_from="nomroute",
        files=[
            FastlineFile("N_BRUIT_ZBR_INFRA_ROUTE_A_LN_090.shp", "R", "A", "LN"),
            FastlineFile("N_BRUIT_ZBR_INFRA_ROUTE_A_LD_090.shp", "R", "A", "LD"),
        ],
    ),
    FastlineTerritory(
        dept="031",
        campaign="2022",
        box_folder_id="444996476634",
        db_value_from="category",
        label_from="nomroute",
        files=[
            FastlineFile("N_BRUIT_ZBR_INFRA_ASF_C_LN_S_031.shp", "R", "C", "LN"),
            FastlineFile("N_BRUIT_ZBR_INFRA_ASF_C_LD_S_031.shp", "R", "C", "LD"),
            FastlineFile("N_BRUIT_ZBR_INFRA_ASF_A_LN_S_031.shp", "R", "A", "LN"),
            FastlineFile("N_BRUIT_ZBR_INFRA_ASF_A_Ld_S_031.shp", "R", "A", "Ld"),
        ],
    ),
]
