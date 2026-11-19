# 查周度文章是否含精确日期范围 + 抽样第二篇验证句式稳定性
import requests, re
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
out = []
for url in ["https://www.nahs.org.cn/jcyj/jghq/202611/t20261117_475741.htm",
            "https://www.nahs.org.cn/jcyj/jghq/202610/t20261009_474865.htm"]:
    r = requests.get(url, headers=UA, timeout=25, verify=False)
    r.encoding = r.apparent_encoding
    html = re.sub(r'<script[\s\S]*?</script>|<style[\s\S]*?</style>', '', r.text)
    body = re.sub(r'<[^>]+>', '', html)
    body = re.sub(r'[ \t\r]+', '', body)
    out.append(f"=== {url[-30:]} ===")
    # 日期范围模式
    m = re.findall(r'\d{1,2}月\d{1,2}日[—–-]\d{1,2}月\d{1,2}日', body)
    out.append(f"  日期范围: {m[:3]}")
    # 监测说明句
    m2 = re.search(r'据[^。]{5,80}监测[^。]*。', body)
    out.append(f"  监测说明: {m2.group(0)[:120] if m2 else '无'}")
    # 仔猪句
    m3 = re.search(r'[^。；]*仔猪[^。；]*。', body)
    out.append(f"  仔猪句: {m3.group(0).strip()[:150] if m3 else '无'}")
open("_art3.txt", "w", encoding="utf-8").write("\n".join(out))
print("done")
