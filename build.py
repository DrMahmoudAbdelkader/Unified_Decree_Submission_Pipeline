import pandas as pd, json
U='/mnt/user-data/uploads/'
s=open(U+'Extract_Refused_Bills_From_Dashboard_and_Reasons_Comparing_Logic_One_Unified_Script_New_Account.py',encoding='utf-8').read().replace('\r\n','\n')
rules=s[s.index('CATEGORY_RULES:'):s.index('UNCATEGORIZED_LABEL = ')]
open('rbrm_rules.py','w',encoding='utf-8').write('from typing import Dict, List\n'+rules)
b=pd.read_excel(U+'Repricing_Analysis_UPDATED.xlsx',sheet_name='By_Item',dtype=str)
json.dump([{'code':r.Item_Code,'name':r.Item_Name_On_Bill.strip(),'price_2017':float(r.New_Unit_Value)} for r in b.itertuples()],
          open('rbrm_prices.json','w',encoding='utf-8'),ensure_ascii=False,indent=1)
