# 提取周度价格文章中的指标段落
import requests, re
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
url = "https://www.nahs.org.cn/jcyj/jghq/202611/t20261117_475741.htm"
r = requests.get(url, headers=UA, timeout=25, verify=False)
r.encoding = r.apparent_encoding
# 只取正文区域（去掉 script/style 后再转纯文本）
html = re.sub(r'<script[\s\S]*?</script>|<style[\s\S]*?</style>', '', r.text)
body = re.sub(r'<[^>]+>', '', html)
body = re.sub(r'[ \t\r]+', '', body)
out = []
for kw in ["仔猪", "生猪", "猪肉", "玉米", "豆粕", "育肥猪", "鸡蛋", "生鲜乳"]:
    sents = re.findall(r'[^。；\n]*' + kw + r'[^。；\n]*[。；]', body)
    for s in sents[:3]:
        s = s.strip()
        if len(s) > 10 and ('元' in s or '%' in s):
            out.append(f"[{kw}] {s[:180]}")
open("_art2.txt", "w", encoding="utf-8").write("\n".join(out))
print("done", len(out))
