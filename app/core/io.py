import pandas as pd

def read_csv_files(file_name: str, reg_name: str):
    df = pd.read_csv(
        file_name,
        sep=",",
        encoding='utf-8-sig',
        decimal=',',
    )
    return df[df['aoi_id'] == reg_name]
pd.set_option('display.max_rows', None)
pd.set_option('display.max_columns', None)
pd.set_option('display.width', None)          # не переносить по ширине терминала
pd.set_option('display.max_colwidth', None)
print(read_csv_files(r'/data/methodology/baseline.csv', 'RU_TVER_01'))