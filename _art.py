# 抓最新周度价格文章，看包含哪些指标
import requests, re
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
url = "https://www.nahs.org.cn/jcyj/jghq/202611/t20261117_475741.htm"
r = requests.get(url, headers=UA, timeout=25, verify=False)
r.encoding = r.apparent_encoding
body = re.sub(r'<[^>]+>', '', r.text)
# 压缩空白便于阅读
body = re.sub(r'\s+', '', body)
out = [f"HTTP {r.status_code} 长度 {len(body)}", "=== 正文前2500字 ===", body[:2500]]
open("_art.txt", "w", encoding="utf-8").write("\n".join(out))
print("done")
