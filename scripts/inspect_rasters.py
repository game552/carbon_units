import rasterio
from pathlib import Path
import re
from typing import TypedDict, Optional
import numpy as np

class Fileinfo(TypedDict):
    region: str
    filepath: Path
    filename: str
    type: Optional[str]
    year: Optional[int]
    end_year: Optional[int]


def parser(base_dir: str):
    base_dir = Path(rf"{base_dir}")

    pattern_biomass = re.compile(r"CCL_Biomass_(\d{4})\.tif")
    pattern_change = re.compile(r"CCL_Change_(\d{4})_(\d{4})\.tif")
    pattern_gfc = re.compile(r"GFC_(\d{4})_v(.*)\.tif")

    parsed_files = []
    for region_dir in base_dir.iterdir():
        if not region_dir.is_dir():
             continue
        region_name = region_dir.name

        for file_path in region_dir.glob("*.tif"):
            filename = file_path.name

            file_info: Fileinfo = {
                "region": region_name,
                "filepath": file_path,
                "filename": filename,
                "type": None,
                "year": None,
                "end_year": None
            }
            match_biomass = pattern_biomass.match(filename)
            match_change = pattern_change.match(filename)
            match_gfc = pattern_gfc.match(filename)
            if match_biomass:
                file_info["type"] = "Biomass"
                match match_biomass.group(1):
                    case str(year_str):
                        file_info["year"] = int(year_str)
                        file_info["end_year"] = None
                parsed_files.append(file_info)

            elif match_change:
                file_info["type"] = "Change"
                match match_change.group(1):
                    case (str(year1), str(year2)):
                        file_info["year"] = int(year1)
                        file_info["end_year"] = int(year2)
                parsed_files.append(file_info)

            elif match_gfc:
                file_info["type"] = "GFC"
                match match_gfc.group(1):
                    case str(year_str):
                        file_info["year"] = int(year_str)
                        file_info["end_year"] = None
                parsed_files.append(file_info)

def read_parsed_files(parsed_files):
    for f in parsed_files:
        if f["type"] == "Biomass" and f["year"] == 2020:
            print(f"\nЧитаем файл: {f['filepath']}")

            with rasterio.open(f["filepath"]) as src:
                data = src.read(out_dtype='float32')

                transform = src.transform

                print(f"Форма массива: {data.shape}")
                print(f"Тип данных: {data.dtype}")