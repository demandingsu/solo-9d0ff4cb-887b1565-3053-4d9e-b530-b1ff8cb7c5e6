# 演示样例

由 `../scripts/make_samples.py`（`app/sample_factory.py`）用 Python 标准库生成，
全部符合本工具的输入画像：本地头内含权威 CRC32 与尺寸、flag bit3=0、
未加密、非 ZIP64、Stored/Deflate。

| 文件 | 内容 | 提交的预期页（`expected_pages.json`） | 预期结果 |
| --- | --- | --- | --- |
| `good_scan.zip` | 6 个合法 PNG 扫描页，Stored/Deflate 交替，含完整中央目录 | `page_001.png` … `page_006.png` | 6 页全部恢复，补扫清单为空 |
| `truncated_scan.zip` | 与完好包同构，`page_005.png` 数据写到约 1/3 处被切断；`page_006` 未写入；无中央目录 | 同上 6 页 | 恢复 page_001–004；page_005=`truncated_data`、page_006=`missing` 进补扫；`scan.stop_offset` = page_005 头偏移 |
| `duplicate_names.zip` | page_001–004 之外，`page_002.png` 以不同内容出现第二次且两份 CRC 均完好 | page_001–004 | 恢复 page_001/003/004；page_002=`duplicate_name` 进补扫 |
| `bad_crc.zip` | 4 个 Stored 页，`page_003.png` 数据区第 24 字节被翻转（长度边界不变） | page_001–004 | 扫描完成；page_003=`crc_mismatch` 补扫；其余 3 页恢复 |
| `no_central_dir.zip` | 4 个本地条目完整，文件在最后一个条目数据结束处截断（中央目录/EOCD 缺失） | page_001–004 | `completed/eof_after_local_entries`，4 页全部恢复 |

重新生成：

```bash
python3 -I ../scripts/make_samples.py
```

> 这些 ZIP 是程序生成的测试数据，可随意上传到 `/docs` 的 `POST /api/recover`
> 试用；`truncated_scan.zip` 与 `no_central_dir.zip` 故意不是完整 ZIP，
> 不能用普通解压工具打开，正是本服务要处理的对象。
