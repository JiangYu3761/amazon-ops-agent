# 竞品监控的默认配送地

为了能复查四小时前同一买家地区看到的商品和价格，每个站点固定一个配送邮编。选点按经济总量选择主要城市经济区，再在区内选一个有公开地址可核对的邮编。各国都市圈的统计边界不同，具体口径见下表。选点日期为 2026-11-30。

| 站点 | 固定邮编 | 配送地区与选择依据 |
| --- | --- | --- |
| US | `10001` | **纽约，曼哈顿**。纽约－纽瓦克－泽西市都市统计区 2023 年名义 GDP 约为 2.30 万亿美元，这一 BEA 都市圈序列止于 2023 年。曼哈顿的 Farley 邮局可用于核对邮编。[BEA 数据，经 FRED 发布](https://fred.stlouisfed.org/series/NGMP35620) · [美国邮政](https://facts.usps.com/largest-retail-space/) |
| CA | `M5X 1A9` | **多伦多，金融区**。加拿大统计局按人口普查都市区公布基本价格 GDP，多伦多为首要经济中心。邮编对应金融区 First Canadian Place。[加拿大统计局表 36-10-0468-01](https://www150.statcan.gc.ca/t1/tbl1/en/tv.action?pid=3610046801) · [楼宇地址](https://fcpex.ca/building-info) |
| UK | `EC2V 7HH` | **伦敦，伦敦金融城**。按英国国家统计局 ITL1 区域口径，2024 年伦敦名义 GDP 约为 6563 亿英镑。选择伦敦金融城 Guildhall 所在邮编。[英国国家统计局表 1](https://www.ons.gov.uk/economy/grossdomesticproductgdp/bulletins/regionaleconomicactivitybygrossdomesticproductuk/1998to2024) · [伦敦金融城市政厅](https://www.guildhall.cityoflondon.gov.uk/find-us) |
| DE | `40213` | **莱茵－鲁尔，杜塞尔多夫**。基尔研究所使用跨城市的大经济区口径，估计莱茵－鲁尔约占德国 GDP 的 15%。该区域含科隆、杜塞尔多夫及鲁尔区多个城市，具体划界会影响排名。采用州府杜塞尔多夫市政厅所在邮编作为统一取样点。[基尔研究所 2026 年研究](https://www.kielinstitut.de/fileadmin/Dateiverwaltung/IfW-Publications/fis-import/048e3f70-4ef6-4a8d-bda2-f799bf3fef7e-KBW49.pdf) · [杜塞尔多夫市政府](https://www.duesseldorf.de/int/infonav/imprint) |
| JP | `100-0005` | **东京，千代田区丸之内**。东京都公布都内生产总值，并将东京列为日本最大的主要经济区。丸之内部分楼宇使用专属邮编，监控统一使用该街区的普通邮编。[东京都产业立地支持中心](https://www.ilsc.metro.tokyo.lg.jp/eng/advantage.html) · [日本邮便](https://www.post.japanpost.jp/cgi-zip/zipcode.php?city=1131010&id=46566&merge=0&pref=13) |

每次采集时仍需通过亚马逊页面确认实际配送邮编。一个邮编只代表该地区一个配送点，报告中的可售、到货时间、价格和排名均需结合该次观测的站点与邮编解读。更换配送地时应保留旧记录，并使用新邮编重新建立基线。
