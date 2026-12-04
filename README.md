# CDN Speedtest

## Usage

Note: You need to replace the file name according to the releases page and your architecture. It's `linux-amd64` currently.

```shell
wget https://github.com/flben233/cdn-speed/releases/download/v20260929-130259/cdn-speed-linux-amd64 && chmod +x ./cdn-speed-linux-amd64 && { ./cdn-speed-linux-amd64; rm -f ./cdn-speed-linux-amd64; }
```

If you want to keep the binary, use this:

```shell
wget https://github.com/flben233/cdn-speed/releases/download/v20260929-130259/cdn-speed-linux-amd64 && chmod +x ./cdn-speed-linux-amd64 && ./cdn-speed-linux-amd64
```

## 自动更新节点

`Update CDN nodes` 工作流按 UTC 日期每隔一天检查一次。也可在 Actions 中手动运行。手动运行默认启用 `dry_run`，候选变更和校验结果会显示在运行摘要里。关闭 dry-run 后，通过校验的变更会更新同一个 PR。合并到 `master` 后，现有发布工作流会重新构建内嵌节点配置的二进制。

归属查询无需配置 token。工作流按 UTC 月份下载并缓存 DB-IP City Lite 和 ASN Lite。Globalping 默认匿名调用，可选的 `GLOBALPING_TOKEN` 提供认证额度。仓库设置需允许 GitHub Actions 创建 PR。运行器需要直连目标 CDN 的 IPv4 和 IPv6 HTTPS，如默认运行器没有 IPv6，可用仓库变量 `NODE_UPDATE_RUNNER` 指定具备此能力的 runner 标签。

更新器先跟随原神、明日方舟官方入口的 HTTPS 跳转，再通过 Globalping 的对应地区（国内加运营商 ASN）测点查询 A 或 AAAA 记录。DB-IP Lite 在本地核对地理位置和国内运营商 ASN，地区测点用 ICMP 核对可达性和延迟（至少两次应答，平均不超过 100 ms），最后直连候选 IP 校验原域名 TLS，并读取 APK 的前 4 字节。每份配置保留现有节点覆盖，所有分组校验通过才会同时写入 URL 和 IP。失败的配置保留原值，摘要会列出失败原因及可用的测量 ID。

如果官方下载入口更换，可用仓库变量 `GENSHIN_DOWNLOAD_ENDPOINT` 或 `ARKNIGHTS_DOWNLOAD_ENDPOINT` 配置新的官方跳转入口。允许的下载域名和 APK 路径规则定义在 `scripts/update_nodes.py`。测点缺失时可查看 Globalping 的对应地区和 ASN 覆盖，脚本会在摘要中指出无法验证的分组。

DB-IP Lite 的位置数据是估算值，流程通过地区测点的 ping 和 APK 请求补充验证。归属地与 ASN 数据由 [DB-IP](https://db-ip.com/) 提供，采用 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 许可。
