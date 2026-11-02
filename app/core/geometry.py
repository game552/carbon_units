import rasterio
import numpy as np

with rasterio.open(r'/data/RU_TVER_01/CCI_Biomass_2015.tif') as src:
    data = src.read()
