#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
使用 pytdx 下载股票和板块数据
作为东方财富API的可靠替代方案
"""

from pytdx.hq import TdxHq_API
import pandas as pd
import logging
import os
import time

# 配置日志
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

# 已验证可用的服务器列表
# 2026-10-15 实测：下面原先标「✓ 可用」的杭州三台能连上，但对任何股票的 1m/日K 都返回空
# （连得上 ≠ 有数据）；104 台 pytdx 内置服务器里只有华泰西安 117.34.114.x 有数据，回溯约 29×800 根 1m。
AVAILABLE_SERVERS = [
    ('117.34.114.15', 7709),     # ✓ 有数据（华泰）
    ('117.34.114.16', 7709),     # ✓ 有数据（华泰）
    ('117.34.114.17', 7709),     # ✓ 有数据（华泰）
    ('60.191.117.167', 7709),    # 2026-10 起连得上但无数据
    ('115.238.56.198', 7709),    # 同上
    ('115.238.90.165', 7709),    # 同上
    # 备用服务器
    ('218.108.98.244', 7709),
    ('218.108.47.69', 7709),
    ('119.147.212.81', 7709),
    ('114.80.80.72', 7709),
]


def get_market(stock_code):
    """
    根据股票代码判断市场
    
    Parameters:
    stock_code: 股票代码，如 '000001' 或 '600000'
    
    Returns:
    int: 0-深圳市场，1-上海市场，2-北交所
    """
    # 北交所：92xxxx（新代码）/ 4、8 开头（老代码）。以前一律归沪市(9)/深市，TDX 取数恒为空
    if stock_code.startswith(('92', '4', '8')):
        return 2
    if stock_code.startswith(('6', '5', '9')):  # 上海市场
        return 1
    else:  # 深圳市场（0, 3, 2开头）
        return 0


# 取数探针：连上后取它最新 1 根 1m，取不到就当这台服务器不可用。
# 必须验证取数——2026-10 杭州三台「连得上但对所有股票返回空」，只校验 connect 时
# 全部下载/修复静默空转，1m 整片停更一个多月没人发现。
PROBE_STOCK = ('000001', 0)   # (代码, 市场)：平安银行，几乎不停牌


def tdx_has_data(api) -> bool:
    """这条连接能不能真的取到数据。"""
    code, market = PROBE_STOCK
    try:
        return bool(api.get_security_bars(8, market, code, 0, 1))
    except Exception:
        return False


# 熔断：一轮把服务器全试完都没有可用的 → 接下来 TDX_DEAD_TTL 秒内直接判不可用。
# 2026-11 实测全部服务器失效时，单次判定要 ~35s；收盘批量 4000+ 只每只都等一遍要几十小时。
_TDX_DEAD_TTL = float(os.environ.get('TDX_DEAD_TTL', '600'))
_tdx_dead_until = [0.0]


def tdx_is_dead() -> bool:
    return time.time() < _tdx_dead_until[0]


def probe_servers_parallel(addrs, check, time_out=5, want=1):
    """并发连 addrs（[(ip, port), ...]），用 check(api)->bool 验证能取数，返回至多 want 条
    [(api, 'ip:port'), ...]（先验证通过的先入选，再按 addrs 优先级排序）；多余的连接会断开。

    以前逐台串行试：每台 connect+探针 1.5~5s，十台全挂要 30s+；并发后最坏约一个 time_out。
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    def _one(ip_port):
        ip, port = ip_port
        addr = f'{ip}:{port}'
        api = TdxHq_API(raise_exception=False)
        try:
            if api.connect(ip, port, time_out=time_out):
                if check(api):
                    return api, addr
                logging.warning(f"TDX {addr} 连得上但取不到数据，跳过")
        except Exception as e:
            logging.debug(f"连接 {addr} 失败: {e}")
        try:
            api.disconnect()
        except Exception:
            pass
        return None, addr

    def _drop(fut):   # 凑够之后才完成的连接：直接断开
        try:
            a, _ = fut.result()
            if a is not None:
                a.disconnect()
        except Exception:
            pass

    addrs = list(addrs)
    if not addrs:
        return []
    ex = ThreadPoolExecutor(max_workers=len(addrs))
    futs = [ex.submit(_one, x) for x in addrs]
    good = []
    try:
        # 凑够 want 条立刻返回，不等连不上的服务器把 time_out 耗完
        for f in as_completed(futs):
            a, ad = f.result()
            if a is not None:
                good.append((a, ad))
                if len(good) >= want:
                    break
    finally:
        for f in futs:
            if not f.done():
                f.add_done_callback(_drop)
        ex.shutdown(wait=False)
    order = {f'{ip}:{port}': i for i, (ip, port) in enumerate(addrs)}
    return sorted(good, key=lambda g: order[g[1]])


# 同一时刻只让一个调用方去探服务器：页面同时触发「补充数据」+ live 刷新时，
# 以前两边各自把十台服务器扫一遍，熔断也是各自扫完才生效。
_connect_lock = __import__('threading').Lock()


def connect_tdx(exclude=(), time_out=5):
    """连一台「连得上且取得到数据」的服务器（并发探测，按 AVAILABLE_SERVERS 优先级取）。

    exclude: 跳过这些 'ip:port'。返回 (api, 'ip:port')；都不行返回 (None, None)。
    熔断期内（见 _TDX_DEAD_TTL）直接返回 (None, None)，调用方会走新浪等兜底源。
    """
    if tdx_is_dead():
        logging.debug('TDX 熔断中，跳过连接')
        return None, None
    with _connect_lock:
        if tdx_is_dead():   # 等锁期间别人刚判了全挂
            return None, None
        cands = [(ip, port) for ip, port in AVAILABLE_SERVERS if f'{ip}:{port}' not in exclude]
        got = probe_servers_parallel(cands, tdx_has_data, time_out=time_out, want=1)
        if got:
            api, addr = got[0]
            logging.info(f"✓ TDX 已连接 {addr}（取数验证通过）")
            return api, addr
        if not exclude:   # 只在「全量试过」时熔断；带 exclude 的是单只换服务器重试，不代表整体失效
            _tdx_dead_until[0] = time.time() + _TDX_DEAD_TTL
            logging.error(f"❌ 没有可用的 TDX 服务器（全部连不上或取不到数据），{_TDX_DEAD_TTL:.0f}s 内跳过 TDX")
        else:
            logging.error("❌ 没有可用的 TDX 服务器（全部连不上或取不到数据）")
        return None, None


class PytdxDownloader:
    """pytdx 数据下载器"""
    
    def __init__(self):
        self.api = None
        self.current_server = None
    
    def connect(self):
        """连接到可用（且取得到数据）的服务器"""
        api, addr = connect_tdx()
        if api is None:
            self.api, self.current_server = None, None
            return False
        ip, port = addr.rsplit(':', 1)
        self.api, self.current_server = api, (ip, int(port))
        return True
    
    def disconnect(self):
        """断开连接"""
        if self.api:
            try:
                self.api.disconnect()
                logging.debug("服务器连接已断开")
            except:
                pass
    
    def get_1m_data(self, stock_code, days=5, use_batch=False):
        """
        获取股票1分钟K线数据
        
        Parameters:
        stock_code: 股票代码，如 '000001' 或 '600000'
        days: 获取天数，默认5天
        use_batch: 是否使用分批模式（突破800根限制），默认False
        
        Returns:
        tuple: (DataFrame, end_date) - 数据和最后日期
        """
        try:
            # 判断市场
            market = get_market(stock_code)
            
            # 如果未连接，尝试连接
            if not self.api or not self.current_server:
                if not self.connect():
                    return pd.DataFrame(), None
            
            # 计算需要获取的K线数量（每天约240根1分钟线）
            bars_needed = days * 240
            
            # 如果不需要分批，且数据量<=800，直接获取
            if not use_batch and bars_needed <= 800:
                return self._get_1m_data_single(stock_code, market, bars_needed)
            
            # 数据量超过800或明确要求分批，使用分批模式
            elif bars_needed > 800 or use_batch:
                logging.info(f"数据量 {bars_needed} 根超过800，使用分批模式")
                return self._get_1m_data_batch(stock_code, market, bars_needed)
            
            # 默认单次获取
            else:
                return self._get_1m_data_single(stock_code, market, bars_needed)
            
        except Exception as e:
            logging.error(f"获取 {stock_code} 数据失败: {e}")
            return pd.DataFrame(), None
    
    def _get_1m_data_single(self, stock_code, market, count):
        """单次获取数据（最多800根）"""
        count = min(count, 800)
        
        logging.info(f"正在获取 {stock_code} 的数据（单次，{count} 根）...")
        
        # 获取1分钟线数据
        data = self.api.get_security_bars(
            8,  # 8表示1分钟线
            market,
            stock_code,
            0,  # 从第0根开始
            count
        )
        
        if not data:
            logging.warning(f"股票 {stock_code} 返回空数据")
            return pd.DataFrame(), None
        
        # 转换为DataFrame
        df = self._process_dataframe(data)
        
        # 获取最后日期
        end_date = df['date'].max().date() if not df.empty else None
        
        logging.info(f"✓ 成功获取 {stock_code} 的 {len(df)} 条记录")
        
        return df, end_date
    
    def _get_1m_data_batch(self, stock_code, market, total_bars):
        """
        分批获取数据（突破800根限制）
        
        Parameters:
        total_bars: 总共需要的K线数量
        """
        all_data = []
        batch_size = 800
        batches_needed = (total_bars + batch_size - 1) // batch_size
        
        logging.info(f"分批获取 {stock_code}: 总计 {total_bars} 根，分 {batches_needed} 批")
        
        for i in range(batches_needed):
            start_pos = i * batch_size
            count = min(batch_size, total_bars - start_pos)
            
            logging.debug(f"批次 {i+1}/{batches_needed}: 位置 {start_pos}, 数量 {count}")
            
            data = self.api.get_security_bars(
                8,  # 1分钟线
                market,
                stock_code,
                start_pos,
                count
            )
            
            if data:
                all_data.extend(data)
                logging.debug(f"  ✓ 批次 {i+1} 获取 {len(data)} 条")
            else:
                logging.warning(f"  ✗ 批次 {i+1} 返回空数据")
                break
            
            # 添加小延迟避免请求过快
            if i < batches_needed - 1:
                import time
                time.sleep(0.1)
        
        if not all_data:
            logging.warning(f"股票 {stock_code} 返回空数据")
            return pd.DataFrame(), None
        
        # 转换为DataFrame
        df = self._process_dataframe(all_data)
        
        # 获取最后日期
        end_date = df['date'].max().date() if not df.empty else None
        
        logging.info(f"✓ 分批成功获取 {stock_code} 的 {len(df)} 条记录")
        
        return df, end_date
    
    def _process_dataframe(self, data):
        """处理原始数据为标准DataFrame"""
        df = pd.DataFrame(data)
        
        if df.empty:
            return df
        
        # 重命名列，匹配东方财富的格式
        df = df.rename(columns={
            'datetime': 'date',
            'open': 'open',
            'high': 'high',
            'low': 'low',
            'close': 'close',
            'vol': 'volume',
            'amount': 'money'
        })
        
        # 转换日期格式
        df['date'] = pd.to_datetime(df['date'])
        
        # 确保包含所有必需的列
        if 'money' not in df.columns:
            df['money'] = 0
        
        # 去重并排序
        df = df.drop_duplicates(subset=['date']).sort_values('date').reset_index(drop=True)

        # 过滤掉非交易时间的数据（9:15-9:29 集合竞价数据）
        # A股交易时间：上午 9:30-11:30，下午 13:00-15:00
        from datetime import time as dt_time
        original_len = len(df)
        df_time = df['date'].dt.time

        morning_start = dt_time(9, 30)
        morning_end = dt_time(11, 30)
        afternoon_start = dt_time(13, 0)
        afternoon_end = dt_time(15, 0)

        valid_time_mask = (
            ((df_time >= morning_start) & (df_time <= morning_end)) |
            ((df_time >= afternoon_start) & (df_time <= afternoon_end))
        )
        df = df[valid_time_mask].reset_index(drop=True)

        filtered_count = original_len - len(df)
        if filtered_count > 0:
            logging.info(f"过滤掉 {filtered_count} 条非交易时间数据（集合竞价等）")

        return df
    
    def __enter__(self):
        """上下文管理器：进入"""
        self.connect()
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        """上下文管理器：退出"""
        self.disconnect()


def download_stock_1m_pytdx(stock_code, days=5):
    """
    便捷函数：使用 pytdx 下载股票1分钟数据

    Parameters:
    stock_code: 股票代码
    days: 获取天数

    Returns:
    tuple: (DataFrame, end_date)
    """
    with PytdxDownloader() as downloader:
        return downloader.get_1m_data(stock_code, days)


class PytdxBoardDownloader:
    """pytdx 板块数据下载器（使用标准行情接口的指数方法）"""

    def __init__(self):
        self.api = None
        self.current_server = None

    def connect(self):
        """连接到标准行情服务器"""
        for server_ip, server_port in AVAILABLE_SERVERS:
            try:
                self.api = TdxHq_API()
                if self.api.connect(server_ip, server_port, time_out=5):
                    self.current_server = (server_ip, server_port)
                    logging.info(f"✓ 板块下载器成功连接到服务器: {server_ip}:{server_port}")
                    return True
            except Exception as e:
                logging.debug(f"连接 {server_ip}:{server_port} 失败: {e}")
                continue

        logging.error("❌ 无法连接到任何行情服务器")
        return False

    def disconnect(self):
        """断开连接"""
        if self.api:
            try:
                self.api.disconnect()
                logging.debug("行情服务器连接已断开")
            except:
                pass

    def get_1m_data(self, board_code, days=5):
        """
        获取板块1分钟K线数据

        Parameters:
        board_code: 板块代码，如 'BK0422'
        days: 获取天数，默认5天

        Returns:
        tuple: (DataFrame, end_date) - 数据和最后日期
        """
        try:
            # 如果未连接，尝试连接
            if not self.api or not self.current_server:
                if not self.connect():
                    return pd.DataFrame(), None

            # 转换板块代码格式：BK0422 -> 880422
            # 东方财富 BK 开头，通达信板块指数 88 开头
            if board_code.startswith('BK'):
                tdx_code = '88' + board_code[2:]
            else:
                tdx_code = board_code

            # 计算需要获取的K线数量（每天约240根1分钟线）
            bars_needed = days * 240

            logging.info(f"正在获取板块 {board_code} (通达信代码: {tdx_code}) 的 {days} 天数据...")

            # 分批获取数据（每次最多800根）
            all_data = []
            batch_size = 800
            batches_needed = (bars_needed + batch_size - 1) // batch_size

            for i in range(batches_needed):
                start_pos = i * batch_size
                count = min(batch_size, bars_needed - start_pos)

                # 使用标准行情接口的 get_index_bars 获取板块指数K线
                # market=1 表示上海（板块指数在上海市场）
                # category=8 表示1分钟线
                data = self.api.get_index_bars(
                    8,      # 1分钟线
                    1,      # 市场（1=上海）
                    tdx_code,
                    start_pos,
                    count
                )

                if data:
                    all_data.extend(data)
                    logging.debug(f"  批次 {i+1}/{batches_needed} 获取 {len(data)} 条")
                else:
                    logging.warning(f"  批次 {i+1}/{batches_needed} 返回空数据")
                    break

                # 添加小延迟
                if i < batches_needed - 1:
                    import time
                    time.sleep(0.1)

            if not all_data:
                logging.warning(f"板块 {board_code} 返回空数据")
                return pd.DataFrame(), None

            # 转换为DataFrame
            df = self._process_dataframe(all_data)

            # 获取最后日期
            end_date = df['date'].max().date() if not df.empty else None

            logging.info(f"✓ 成功获取板块 {board_code} 的 {len(df)} 条记录")

            return df, end_date

        except Exception as e:
            logging.error(f"获取板块 {board_code} 数据失败: {e}")
            import traceback
            logging.debug(traceback.format_exc())
            return pd.DataFrame(), None

    def _process_dataframe(self, data):
        """处理原始数据为标准DataFrame"""
        df = pd.DataFrame(data)

        if df.empty:
            return df

        # 重命名列
        df = df.rename(columns={
            'datetime': 'date',
            'open': 'open',
            'high': 'high',
            'low': 'low',
            'close': 'close',
            'vol': 'volume',
            'amount': 'money'
        })

        # 转换日期格式
        df['date'] = pd.to_datetime(df['date'])

        # 确保包含所有必需的列
        if 'money' not in df.columns:
            df['money'] = 0

        # 只保留必需的列
        required_cols = ['date', 'open', 'close', 'high', 'low', 'volume', 'money']
        for col in required_cols:
            if col not in df.columns:
                df[col] = 0
        df = df[required_cols]

        # 去重并排序
        df = df.drop_duplicates(subset=['date']).sort_values('date').reset_index(drop=True)

        # 过滤非交易时间
        from datetime import time as dt_time
        original_len = len(df)
        df_time = df['date'].dt.time

        morning_start = dt_time(9, 30)
        morning_end = dt_time(11, 30)
        afternoon_start = dt_time(13, 0)
        afternoon_end = dt_time(15, 0)

        valid_time_mask = (
            ((df_time >= morning_start) & (df_time <= morning_end)) |
            ((df_time >= afternoon_start) & (df_time <= afternoon_end))
        )
        df = df[valid_time_mask].reset_index(drop=True)

        filtered_count = original_len - len(df)
        if filtered_count > 0:
            logging.info(f"过滤掉 {filtered_count} 条非交易时间数据")

        return df

    def __enter__(self):
        self.connect()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.disconnect()


def download_board_1m_pytdx(board_code, days=5):
    """
    便捷函数：使用 pytdx 下载板块1分钟数据

    Parameters:
    board_code: 板块代码，如 'BK0422'
    days: 获取天数

    Returns:
    tuple: (DataFrame, end_date)
    """
    with PytdxBoardDownloader() as downloader:
        return downloader.get_1m_data(board_code, days)


def download_daily_pytdx(stock_code, days=365):
    """
    使用 pytdx 下载日线数据（股票和板块通用）

    Parameters:
    stock_code: 股票代码（如 '000001'）或板块代码（如 'BK0420'）
    days: 获取天数，默认365天

    Returns:
    tuple: (DataFrame, end_date)
    """
    api = TdxHq_API()
    connected = False

    for server_ip, server_port in AVAILABLE_SERVERS:
        try:
            if api.connect(server_ip, server_port, time_out=5):
                connected = True
                logging.info(f"[pytdx日线] 连接服务器: {server_ip}:{server_port}")
                break
        except Exception:
            continue

    if not connected:
        logging.error("[pytdx日线] 无法连接到任何服务器")
        return pd.DataFrame(), None

    try:
        is_board = stock_code.startswith('BK')

        if is_board:
            tdx_code = '88' + stock_code[2:]
            market = 1
        else:
            market = get_market(stock_code)
            tdx_code = stock_code

        # 分批获取（每次最多800根）
        all_data = []
        batch_size = 800
        total_needed = min(days, 3000)
        batches = (total_needed + batch_size - 1) // batch_size

        for i in range(batches):
            start_pos = i * batch_size
            count = min(batch_size, total_needed - start_pos)

            if is_board:
                data = api.get_index_bars(9, market, tdx_code, start_pos, count)
            else:
                data = api.get_security_bars(9, market, tdx_code, start_pos, count)

            if data:
                all_data.extend(data)
            else:
                break

            if i < batches - 1:
                import time
                time.sleep(0.05)

        api.disconnect()

        if not all_data:
            logging.warning(f"[pytdx日线] {stock_code} 返回空数据")
            return pd.DataFrame(), None

        df = pd.DataFrame(all_data)
        df = df.rename(columns={
            'datetime': 'date', 'vol': 'volume', 'amount': 'money'
        })
        df['date'] = pd.to_datetime(df['date'])

        if 'money' not in df.columns:
            df['money'] = 0

        required = ['date', 'open', 'close', 'high', 'low', 'volume', 'money']
        for col in required:
            if col not in df.columns:
                df[col] = 0
        df = df[required]

        df = df.drop_duplicates(subset=['date']).sort_values('date').reset_index(drop=True)

        end_date = df['date'].max().date() if not df.empty else None
        logging.info(f"[pytdx日线] {stock_code} 成功获取 {len(df)} 条日线数据")

        return df, end_date

    except Exception as e:
        logging.error(f"[pytdx日线] {stock_code} 失败: {e}")
        api.disconnect()
        return pd.DataFrame(), None


# 测试代码
if __name__ == "__main__":
    print("=" * 80)
    print("pytdx 数据下载测试")
    print("=" * 80)
    print()
    
    # 测试1: 单次获取（≤800根）
    print("测试 1: 平安银行 (000001) - 单次获取 2天数据")
    print("-" * 80)
    with PytdxDownloader() as downloader:
        df, end_date = downloader.get_1m_data('000001', days=2)
        if not df.empty:
            print(f"✓ 成功获取 {len(df)} 条数据")
            print(f"最后日期: {end_date}")
            print(f"时间跨度: {(df['date'].max() - df['date'].min()).days} 天")
            print(f"数据列: {df.columns.tolist()}")
            print(df.head(3))
        else:
            print("✗ 获取失败")
    
    print()
    print("=" * 80)
    
    # 测试2: 分批获取（>800根）
    print("测试 2: 贵州茅台 (600519) - 分批获取 10天数据")
    print("-" * 80)
    with PytdxDownloader() as downloader:
        df2, end_date2 = downloader.get_1m_data('600519', days=10, use_batch=True)
        if not df2.empty:
            print(f"✓ 成功获取 {len(df2)} 条数据")
            print(f"最后日期: {end_date2}")
            print(f"时间跨度: {(df2['date'].max() - df2['date'].min()).days} 天")
            print("\n最近5条:")
            print(df2.tail())
        else:
            print("✗ 获取失败")
    
    print()
    print("=" * 80)
    
    # 测试3: 使用便捷函数
    print("测试 3: 使用便捷函数 (1天数据)")
    print("-" * 80)
    df3, end_date3 = download_stock_1m_pytdx('000001', days=1)
    if not df3.empty:
        print(f"✓ 成功获取 {len(df3)} 条数据")
        print(f"最后日期: {end_date3}")
    else:
        print("✗ 获取失败")
    
    print()
    print("=" * 80)
    print("测试完成")
    print("=" * 80)
    print()
    print("💡 说明:")
    print("  - pytdx 单次最多 800 根K线（约3天）")
    print("  - days <= 3: 自动单次获取")
    print("  - days > 3: 自动分批获取")
    print("  - 可通过 use_batch=True 强制分批模式")

