"""Live plot of one ADC input: raw, filtered and moving average.

Development tool (needs requirements-dev.txt). Run on the Pi with the backend stopped,
because it reads the ADC directly:

    python tools/plot_adc.py [address] [channel]      e.g.  python tools/plot_adc.py 0x48 0
"""
import asyncio
import matplotlib.pyplot as plt
from matplotlib.animation import FuncAnimation
from collections import deque
import numpy as np
from scipy.signal import savgol_filter, medfilt, butter, lfilter
from pathlib import Path

class ADCPlotter:
    def __init__(self, read_voltage_mv, window_size=25, filter_type='lpf'):
        self.read_voltage_mv = read_voltage_mv  # callable returning the current voltage in mV
        self.window_size = window_size
        self.filter_type = filter_type
        
        # Data buffers
        self.raw_data = deque(maxlen=500)
        self.filtered_data = deque(maxlen=500)
        self.smoothed_data = deque(maxlen=500)
        self.time_data = deque(maxlen=500)
        self.moving_avg_buffer = deque(maxlen=window_size)
        
        self.counter = 0
        
        # Setup plot
        plt.style.use('dark_background')
        self.fig, (self.ax1, self.ax2, self.ax3) = plt.subplots(3, 1, figsize=(14, 10))
        self.fig.suptitle('Live ADC Data: Raw → Filtered → Moving Average', fontsize=16, fontweight='bold')
        
        # Raw data plot
        self.line1, = self.ax1.plot([], [], 'r-', linewidth=1, label='Raw ADC', alpha=0.8)
        self.ax1.set_ylabel('Voltage (mV)', fontsize=12)
        self.ax1.set_title('Raw ADC Reading', fontsize=14)
        self.ax1.grid(True, alpha=0.3)
        self.ax1.legend(loc='upper right')
        
        # Filtered data plot
        self.line2, = self.ax2.plot([], [], 'c-', linewidth=1.5, label=f'{filter_type.upper()} Filter', alpha=0.9)
        self.ax2.set_ylabel('Voltage (mV)', fontsize=12)
        self.ax2.set_title(f'After {filter_type.upper()} Filter', fontsize=14)
        self.ax2.grid(True, alpha=0.3)
        self.ax2.legend(loc='upper right')
        
        # Moving average plot
        self.line3, = self.ax3.plot([], [], 'g-', linewidth=2, label=f'Moving Avg (n={window_size})')
        self.ax3.set_xlabel('Sample Count', fontsize=12)
        self.ax3.set_ylabel('Voltage (mV)', fontsize=12)
        self.ax3.set_title(f'Moving Average (n={window_size})', fontsize=14)
        self.ax3.grid(True, alpha=0.3)
        self.ax3.legend(loc='upper right')
        
        plt.tight_layout()
    
    def apply_filter(self, data):
        """Apply filter to reduce noise"""
        if len(data) < 5:
            return np.array(data)
        
        data_array = np.array(data)
        
        if self.filter_type == 'savgol':
            # Savitzky-Golay filter (polynomial smoothing)
            window = min(11, len(data) if len(data) % 2 == 1 else len(data) - 1)
            if window < 5:
                window = 5
            return savgol_filter(data_array, window, 3)
        
        elif self.filter_type == 'median':
            # Median filter (good for spike removal)
            kernel_size = min(5, len(data))
            if kernel_size % 2 == 0:
                kernel_size -= 1
            return medfilt(data_array, kernel_size=kernel_size)
        
        elif self.filter_type == 'ema':
            # Exponential moving average
            alpha = 0.3
            result = [data_array[0]]
            for i in range(1, len(data_array)):
                result.append(alpha * data_array[i] + (1 - alpha) * result[-1])
            return np.array(result)
            
        elif self.filter_type == 'lpf':
            # Butterworth Low Pass Filter
            # Passes low frequencies (actual signal) and rejects high freq (noise)
            fs = 5.0        # Sampling frequency
            cutoff = 0.8    # Cutoff frequency in Hz
            order = 2       # Filter order
            nyq = 0.5 * fs
            normal_cutoff = cutoff / nyq
            b, a = butter(order, normal_cutoff, btype='low', analog=False)
            y = lfilter(b, a, data_array)
            return y

        elif self.filter_type == 'hpf':
            # Butterworth High Pass Filter
            fs = 5.0        
            cutoff = 0.5    
            order = 2       
            nyq = 0.5 * fs
            normal_cutoff = cutoff / nyq
            b, a = butter(order, normal_cutoff, btype='high', analog=False)
            y = lfilter(b, a, data_array)
            return y
            
        elif self.filter_type == 'bpf':
            # Butterworth Band Pass Filter
            fs = 5.0        
            lowcut = 0.1    
            highcut = 2.0   
            order = 2       
            nyq = 0.5 * fs
            low = lowcut / nyq
            high = highcut / nyq
            b, a = butter(order, [low, high], btype='band', analog=False)
            y = lfilter(b, a, data_array)
            return y
        
        return data_array
    
    def update(self, frame):
        try:
            voltage_mv = self.read_voltage_mv()
            if voltage_mv is None:
                return self.line1, self.line2, self.line3
            
            # Update raw data
            self.raw_data.append(voltage_mv)
            self.time_data.append(self.counter)
            
            # Apply filter to last N samples
            if len(self.raw_data) >= 5:
                filtered = self.apply_filter(list(self.raw_data))
                filtered_value = filtered[-1]
            else:
                filtered_value = voltage_mv
            
            self.filtered_data.append(filtered_value)
            
            # Update moving average buffer (on filtered data)
            self.moving_avg_buffer.append(filtered_value)
            moving_avg = np.mean(self.moving_avg_buffer)
            self.smoothed_data.append(moving_avg)
            
            self.counter += 1
            
            # Update plots
            if len(self.time_data) > 0:
                self.line1.set_data(list(self.time_data), list(self.raw_data))
                self.line2.set_data(list(self.time_data), list(self.filtered_data))
                self.line3.set_data(list(self.time_data), list(self.smoothed_data))
                
                # Auto-scale
                for ax in [self.ax1, self.ax2, self.ax3]:
                    ax.relim()
                    ax.autoscale_view()
                
                # Update stats
                if len(self.raw_data) > 10:
                    raw_std = np.std(list(self.raw_data)[-100:])
                    filtered_std = np.std(list(self.filtered_data)[-100:])
                    smooth_std = np.std(list(self.smoothed_data)[-100:])
                    
                    self.ax1.set_title(
                        f'Raw ADC | Current: {voltage_mv:.2f}mV | Std Dev: {raw_std:.2f}mV | Noise Level: HIGH',
                        fontsize=11
                    )
                    self.ax2.set_title(
                        f'{self.filter_type.upper()} Filter | Current: {filtered_value:.2f}mV | Std Dev: {filtered_std:.2f}mV | Low Pass (Cutoff 0.8Hz)',
                        fontsize=11
                    )
                    self.ax3.set_title(
                        f'Moving Avg (n={self.window_size}) | Current: {moving_avg:.2f}mV | Std Dev: {smooth_std:.2f}mV',
                        fontsize=11
                    )
        
        except Exception as e:
            print(f"Error updating plot: {e}")
        
        return self.line1, self.line2, self.line3
    
    def run(self):
        ani = FuncAnimation(
            self.fig, 
            self.update, 
            interval=200,  # Update every 200ms
            blit=True,
            cache_frame_data=False
        )
        plt.show()


# Standalone script to run the plotter
if __name__ == "__main__":
    import sys
    sys.path.append(str(Path(__file__).resolve().parent.parent))
    
    from app.domain.real_adc import get_real_adc, parse_adc_address

    address = parse_adc_address(sys.argv[1] if len(sys.argv) > 1 else "0x48")
    channel = int(sys.argv[2]) if len(sys.argv) > 2 else 0
    adc = get_real_adc()
    if address is None or not adc.is_available():
        sys.exit("ADC not available (run this on the Pi, address 0x48-0x4B)")

    def read_voltage_mv():
        samples = adc.read_samples_mv(address, channel, 1)
        return samples[0] if samples else None

    # Filter options: 'savgol', 'median', 'ema', 'lpf', 'hpf', 'bpf'
    filter_type = 'lpf'  # Set to Low Pass Filter as requested
    
    # Create and run plotter
    plotter = ADCPlotter(read_voltage_mv, window_size=25, filter_type=filter_type)
    print("🎨 Starting live ADC plotter...")
    print("📊 Red line: Raw ADC data (noisy)")
    print(f"📉 Cyan line: {filter_type.upper()} filtered data (Low Pass)")
    print("📈 Green line: Moving average (n=25)")
    print("Press Ctrl+C to stop")
    
    try:
        plotter.run()
    except KeyboardInterrupt:
        print("\n✅ Plotter stopped")