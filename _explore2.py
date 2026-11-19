# nahs 价格行情栏目的完整文章列表
import requests, re
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
r = requests.get("https://www.nahs.org.cn/jcyj/jghq/", headers=UA, timeout=25, verify=False)
r.encoding = r.apparent_encoding
anchors = re.findall(r'<a\s[^>]*href="([^"]+)"[^>]*>\s*([^<]{2,100})\s*</a>', r.text)
out = [f"共 {len(anchors)} 链接，含日期路径的文章："]
for u, t in anchors:
    if re.search(r'/\d{6}/t\d{8}', u):   # 文章 URL 形如 202611/t20261116_xxx.htm
        out.append(f"  {t.strip()} -> {u}")
open("_explore2.txt", "w", encoding="utf-8").write("\n".join(out))
print("done", len(out))
