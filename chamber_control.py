import socket
import time
import json
import os


class ChamberController:
    def __init__(self, ip='10.14.152.247', port=2049):
        self.ip = ip
        self.port = port
        self.delim = b'\xb6'
        self.cr = b'\r'
        self.client_socket = None

    def connect(self):
        print(f"Connecting to Weiss Chamber at {self.ip}:{self.port}...")
        self.client_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.client_socket.settimeout(10.0)
        self.client_socket.connect((self.ip, self.port))
        print("Chamber Connected.\n")

    def disconnect(self):
        if self.client_socket:
            self.client_socket.close()
            print("\nConnection closed.")

    def _send_command(self, cmd_id, arglist, description=""):
        """封裝 SIMPAC simserv 指令並印出回傳結果"""
        cmd = cmd_id.encode('latin-1') + self.delim + b'1'  # Chamber index 1
        for arg in arglist:
            cmd += self.delim + str(arg).encode('latin-1')
        cmd += self.cr

        self.client_socket.send(cmd)
        data = self.client_socket.recv(512)

        # 解析並印出回傳值 (格式通常為: 1 | 數值)
        response = data.replace(self.delim, b' | ').decode('latin-1').strip()
        print(f"[{description}] -> Sent: {cmd_id} | Response: {response}")
        return response

    def get_actual_temp(self):
        """發送 11004 指令讀取當前實際溫度"""
        response = self._send_command('11004', ['1'], "Query Actual Temp")
        # 回傳格式範例: "1 | 24.95"，以 '|' 切割並取出後面數值轉為 float
        parts = response.split('|')
        if len(parts) >= 2 and parts[0].strip() == '1':
            return float(parts[1].strip())
        else:
            raise RuntimeError(f"Failed to read actual temperature. Response: {response}")

    def wait_for_temp(self, target_temp, tolerance=0.5, poll_interval=5):
        """
        等待恆溫箱實際溫度到達目標溫度範圍內
        :param target_temp: 目標溫度 (°C)
        :param tolerance: 容許誤差範圍 (±°C)，預設 ±0.5°C
        :param poll_interval: 輪詢檢查間隔秒數，預設 5 秒
        """
        print(f">> Waiting for temperature to reach {target_temp} °C (Tolerance: ±{tolerance} °C)...")
        while True:
            current_temp = self.get_actual_temp()
            diff = abs(current_temp - target_temp)

            if diff <= tolerance:
                print(f">> Target temperature reached! Current: {current_temp:.2f} °C")
                break

            print(
                f"   Current: {current_temp:.2f} °C | Target: {target_temp} °C (Diff: {diff:.2f} °C). Waiting {poll_interval}s...")
            time.sleep(poll_interval)

    def _handle_duration(self, duration):
        """處理測試時間，包含 Continuous 模式"""
        if duration == "continuous":
            print(">> Continuous mode. Holding temperature indefinitely (Press Ctrl+C to skip/stop).")
            try:
                while True:
                    time.sleep(1)
            except KeyboardInterrupt:
                print("\n>> Continuous mode interrupted.")
        elif duration > 0:
            print(f">> Holding for {duration} minute(s)...")
            time.sleep(duration * 60)
        else:
            print(">> Instant step (Duration 0).")

    def _calculate_rate(self, start_temp, target_temp, duration):
        """防呆機制：Ramp 不支援 continuous，並計算 K/min 速率"""
        if duration == "continuous":
            raise ValueError("Error: Ramp steps do not support 'continuous' duration.")
        return round(abs(target_temp - start_temp) / duration, 2)

    # ------------------ Chamber Control Steps ------------------

    def initial_test(self, params):
        print("\n=== Step 1: Initial Test ===")
        target = params['temp']
        self._send_command('11001', ['1', target], "Set Target Temp")
        self._send_command('14001', ['1', '1'], "Start Chamber")

        # 確保實際溫度已經到達設定值 (例如 25°C) 後，才開始計時或往下做
        self.wait_for_temp(target_temp=target, tolerance=0.5, poll_interval=5)

        self._handle_duration(params['duration'])

    def ramp_down(self, params):
        print("\n=== Step 2: Ramp Down ===")
        rate = self._calculate_rate(params['start_temp'], params['target_temp'], params['duration'])

        self._send_command('11072', ['1', rate], f"Set Gradient Down ({rate} K/min)")
        self._send_command('11001', ['1', params['target_temp']], "Set Target Temp")
        self._handle_duration(params['duration'])

        # 斜率執行完畢後重置為 0，避免影響後續行為
        self._send_command('11072', ['1', '0.0'], "Reset Gradient Down")

    def low_temp_test(self, params):
        print("\n=== Step 3: Low Temp Test ===")
        self._send_command('11001', ['1', params['temp']], "Ensure Target Temp")
        self._handle_duration(params['duration'])

    def ramp_up(self, params):
        print("\n=== Step 4: Ramp Up ===")
        rate = self._calculate_rate(params['start_temp'], params['target_temp'], params['duration'])

        self._send_command('11068', ['1', rate], f"Set Gradient Up ({rate} K/min)")
        self._send_command('11001', ['1', params['target_temp']], "Set Target Temp")
        self._handle_duration(params['duration'])

        # 斜率執行完畢後重置為 0
        self._send_command('11068', ['1', '0.0'], "Reset Gradient Up")

    def high_temp_test(self, params):
        print("\n=== Step 5: High Temp Test ===")
        self._send_command('11001', ['1', params['temp']], "Ensure Target Temp")
        self._handle_duration(params['duration'])

    def return_ambient(self, params):
        print("\n=== Step 6: Return Ambient ===")
        rate = self._calculate_rate(params['start_temp'], params['target_temp'], params['duration'])

        self._send_command('11072', ['1', rate], f"Set Gradient Down ({rate} K/min)")
        self._send_command('11001', ['1', params['target_temp']], "Set Target Temp")
        self._handle_duration(params['duration'])

        self._send_command('11072', ['1', '0.0'], "Reset Gradient Down")

    def final_verification(self, params):
        print("\n=== Step 7: Final Verification ===")
        self._send_command('11001', ['1', params['temp']], "Ensure Target Temp")
        self._handle_duration(params['duration'])

        # 測試結束，關閉恆溫箱
        self._send_command('14001', ['1', '0'], "Stop Chamber")


def load_or_create_profile(file_path):
    """讀取 JSON 參數檔，若檔案不存在則自動生成預設檔案"""
    default_profile = {
        "initial_test": {
            "temp": 25,
            "duration": 0
        },
        "ramp_down": {
            "start_temp": 25,
            "target_temp": -40,
            "duration": 17
        },
        "low_temp_test": {
            "temp": -40,
            "duration": 30
        },
        "ramp_up": {
            "start_temp": -40,
            "target_temp": 85,
            "duration": 32
        },
        "high_temp_test": {
            "temp": 85,
            "duration": 30
        },
        "return_ambient": {
            "start_temp": 85,
            "target_temp": 25,
            "duration": 15
        },
        "final_verification": {
            "temp": 25,
            "duration": 3.5
        }
    }

    if not os.path.exists(file_path):
        print(f"File '{file_path}' not found. Creating default profile...")
        with open(file_path, 'w', encoding='utf-8') as f:
            json.dump(default_profile, f, indent=4)
        print(f"Default profile '{file_path}' created successfully.\n")
        return default_profile
    else:
        print(f"Loading profile from '{file_path}'...\n")
        with open(file_path, 'r', encoding='utf-8') as f:
            return json.load(f)


if __name__ == "__main__":
    profile_file = 'chamber_profile.json'
    profile = load_or_create_profile(profile_file)

    controller = ChamberController(ip='192.168.121.100', port=2049)

    try:
        controller.connect()

        controller.initial_test(profile['initial_test'])
        controller.ramp_down(profile['ramp_down'])
        controller.low_temp_test(profile['low_temp_test'])
        controller.ramp_up(profile['ramp_up'])
        controller.high_temp_test(profile['high_temp_test'])
        controller.return_ambient(profile['return_ambient'])
        controller.final_verification(profile['final_verification'])

        print("\n✅ Chamber Test Profile Completed Successfully!")

    except ValueError as ve:
        print(f"\nConfiguration Error: {ve}")
    except Exception as e:
        print(f"\nExecution Error: {e}")
    finally:
        controller.disconnect()