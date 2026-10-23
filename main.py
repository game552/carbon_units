from carbon_units import *

table = load_baseline_table(r"C:\Users\brooo\PycharmProjects\bd\data\methodology\baseline.csv")
print(verify_table(table) or "таблица согласована с формулами")

parts = [Part("RU_TVER_01", area_ha=40, y_start=2023, y_end=2026),
         Part("RU_VOLOGDA_02", area_ha=60, y_start=2023, y_end=2026)]
E_base = baseline_emissions(parts, table)
