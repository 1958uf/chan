# 探查两个官方站点的价格数据栏目结构
import requests, re
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
out = []

def fetch(url):
    r = requests.get(url, headers=UA, timeout=25, verify=False)
    r.encoding = r.apparent_encoding
    return r

# 1) 农业农村部畜牧兽医局监测预警首页——找所有子栏目链接
r = fetch("https://xmsyj.moa.gov.cn/jcyj/index.htm")
anchors = re.findall(r'<a\s[^>]*href="([^"]+)"[^>]*>\s*([^<]{2,60})\s*</a>', r.text)
out.append(f"【xmsyj·监测预警】共 {len(anchors)} 个链接：")
for u, t in anchors:
    out.append(f"  {t.strip()} -> {u}")

# 2) 全国畜牧总站 价格行情栏目
try:
    r2 = fetch("https://www.nahs.org.cn/jcyj/jghq/")
    anchors2 = re.findall(r'<a\s[^>]*href="([^"]+)"[^>]*>\s*([^<]{2,80})\s*</a>', r2.text)
    out.append(f"\n【nahs·价格行情】HTTP {r2.status_code} 共 {len(anchors2)} 个链接：")
    for u, t in anchors2[:20]:
        out.append(f"  {t.strip()} -> {u}")
except Exception as e:
    out.append(f"\n【nahs·价格行情】异常: {str(e)[:100]}")

open("_explore_result.txt", "w", encoding="utf-8").write("\n".join(out))
print("done")
