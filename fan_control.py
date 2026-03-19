#!/usr/bin/python
import os
import time
import logging
import glob
import subprocess
import shutil
from systemd.journal import JournalHandler

# Set debug mode based on the environment variable "DEBUG"
# The DEBUG variable can be set to "true", "True", or "1" (case-insensitive)
DEBUG = os.environ.get("DEBUG", "1").lower() in ["1", "true", "on"]

if DEBUG:
    logging.basicConfig(
        level=logging.DEBUG, format="%(asctime)s - %(levelname)s - %(message)s"
    )
else:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(levelname)s - %(message)s",
        handlers=[
            JournalHandler(
                SYSLOG_IDENTIFIER="fan_control"
            ),  # Send logs to systemd journal
            #       logging.FileHandler('/var/log/fan_controller.log'),  # Optional: Log to a file as well
        ],
    )


logger = logging.getLogger(__name__)

# Configuration variables
SLEEP_TIME = 5 if DEBUG else 15

MIN_STATE = 0  # if you set it to 0, the fan will switch off when temperature falls below LOWER_TEMP_THRESHOLD

LOWER_TEMP_THRESHOLD = 45.0
UPPER_TEMP_THRESHOLD = 65.0
MIN_DELTA = 0.5  # Minimum temperature change to trigger spin-down

NVME_DEVICES = "/dev/nvme?"
NVME_COMMAND = "nvme"

THERMAL_DIR = "/sys/class/thermal"
DEVICE_TYPE_PWM_FAN = "pwm-fan"
THERMAL_ZONE_NAME = "thermal_zone"
DEVICE_NAME_COOLING = "cooling_device"
FILE_NAME_CUR_STATE = "cur_state"

# Global variable to track the temperature at the time of the last state change
last_action_temp = None

def format_temp(value):
    """
    Formats a temperature value to a string with two decimal places and a Celsius symbol.

    Args:
        value (float): The temperature value to format.

    Returns:
        str: The formatted temperature string.

    Raises:
        None
    """
    res = f"{value:.2f}°C"
    return res


def get_fan_device():
    """
    Finds the PWM fan device in the thermal directory.

    Returns:
        str: The path to the fan device if found, None otherwise.

    Raises:
        Exception: If an error occurs while reading the type file.
    """
    for device in os.listdir(THERMAL_DIR):
        if device.startswith(DEVICE_NAME_COOLING):
            dev_path = os.path.join(THERMAL_DIR, device)
            type_file = os.path.join(dev_path, "type")
            try:
                with open(type_file, "r") as f:
                    if DEVICE_TYPE_PWM_FAN in f.read().strip():
                        return dev_path
            except Exception as e:
                logger.error(f"Error while getting fan device: {e}")
    return None


def get_fan_speed(device):
    """
    Reads the current speed (state) of the fan.

    Args:
        device (str): The path to the fan device.

    Returns:
        int: The current fan speed state, or 0 if an error occurs.

    Raises:
        Exception: If an error occurs while reading the state file.
    """
    try:
        cur_state_file = os.path.join(device, FILE_NAME_CUR_STATE)
        with open(cur_state_file, "r") as f:
            res = int(f.read().strip())
            return res
    except Exception as e:
        logger.error(f"Error getting fan speed: {e}")
    return 0


def set_fan_speed(device, speed):
    """
    Sets the fan speed to the specified state.

    Args:
        device (str): The path to the fan device.
        speed (int): The desired fan speed state.

    Returns:
        bool: True if successful, False otherwise.

    Raises:
        Exception: If an error occurs while writing to the state file.
    """
    try:
        logger.warning(f"setting fan speed to {speed}")
        cur_state_file = os.path.join(device, FILE_NAME_CUR_STATE)
        with open(cur_state_file, "w") as f:
            f.write(str(speed))
        return True
    except Exception as e:
        logger.error(f"Error setting fan speed: {e}")
    return False


def get_temperature_slots():
    """
    Creates predefined temperature thresholds and corresponding fan states.

    Returns:
        list of tuples: Each tuple contains (fan_state, temperature_threshold)

    Raises:
        Exception: If an error occurs while getting the max_state.
    """
    res = None
    max_state = 0
    fan_device = get_fan_device()
    try:
        with open(f"{fan_device}/max_state", "r") as f:
            max_state = int(f.read().strip())
    except Exception as e:
        logger.error(f"Error while getting temperature slots: {e}")
        max_state = 0

    if max_state <= 0:
        logger.error(f"max_state could not be determined for {fan_device}")
    else:
        temperature_range = UPPER_TEMP_THRESHOLD - LOWER_TEMP_THRESHOLD
        
        slots = max_state 
        step = temperature_range / (slots - 1) if slots > 1 else 0
        
        res = [(x + 1, x * step + LOWER_TEMP_THRESHOLD) for x in range(slots)]
    return res


def adjust_speed_based_on_temperature(current_temp):
    """
    Adjusts the fan speed based on the current temperature.

    Args:
        current_temp (float): The current temperature.

    Returns:
        None

    Raises:
        None
    """
    global last_action_temp
    
    temperature_slots = get_temperature_slots()
    
    # Determine desired slot based on thresholds
    if current_temp < LOWER_TEMP_THRESHOLD:
        desired_slot = (MIN_STATE, LOWER_TEMP_THRESHOLD)
    else:
        desired_slot = [
            (state, temp) for state, temp in temperature_slots if current_temp >= temp
        ]
        desired_slot = desired_slot[-1] if desired_slot else temperature_slots[0]

    logger.debug(
        f"desired_slot (current_temp: {format_temp(current_temp)}): {desired_slot} (out of {temperature_slots})"
    )

    desired_state, _ = desired_slot

    # Update fan speed only if needed
    fan_device = get_fan_device()
    if get_fan_speed(fan_device) != desired_state:
        # Hysteresis check to prevent bouncing back and forth
        if last_action_temp is not None:
            temp_diff = abs(current_temp - last_action_temp)
            current_state = get_fan_speed(fan_device)
            if temp_diff < MIN_DELTA and desired_state < current_state:
                # Silently return without logging to keep the console clean
                return

        logger.info(
            f"fan speed needs to be changed to: {desired_state} (current_temp: {format_temp(current_temp)} | slot: {desired_slot})"
        )
        if set_fan_speed(fan_device, desired_state):
            last_action_temp = current_temp


def check_command_exists(command):
    """
    Checks if a given command exists in the system PATH.

    Args:
        command (str): The command to check.

    Returns:
        bool: True if the command exists, False otherwise.

    Raises:
        None
    """
    res = shutil.which(command) is not None
    return res


def get_current_nvme_temperatures():
    """
    Reads the NVME temperatures using the nvme command.

    Returns:
        list of tuples: The list of nvme devices and their max temperatures.

    Raises:
        Exception: If an error occurs while reading temperature data.
    """
    temps = []
    try:
        if not check_command_exists(NVME_COMMAND):
            return temps
            
        custom_env = os.environ.copy()
        custom_env["LC_ALL"] = "C"
        custom_env["LANG"] = "C"

        nvme_devices = glob.glob(NVME_DEVICES)
        for device in nvme_devices:
            try:
                logger.debug(f"Getting temperatures for nvme: {device}")
                result = subprocess.run(
                    [NVME_COMMAND, "smart-log", device],
                    capture_output=True,
                    text=True,
                    check=True,
                    env=custom_env 
                )

                device_temps = []
                for line in result.stdout.splitlines():
                    if line.lower().startswith("temperature") and ":" in line:
                        parts = line.split(":")
                        if len(parts) > 1:
                            temp_str = parts[1].strip().split()[0]
                            temp_str = "".join([x for x in temp_str if x.isnumeric() or x == '.'])
                            try:
                                if temp_str:
                                    device_temps.append(float(temp_str))
                            except ValueError:
                                logger.error(f"Error converting temperature to float: {temp_str}")
                                
                if device_temps:
                    max_temp_for_drive = max(device_temps)
                    device_name = os.path.basename(device)
                    temps.append((device_name, max_temp_for_drive))
                else:
                    logger.error(f"Could not find any valid temperature sensors for {device}")

            except subprocess.CalledProcessError as e:
                logger.error(f"Command failed with error: {e.stderr}")
            except Exception as e:
                logger.error(f"Command failed with error: {e}")
    except Exception as e:
        logger.error(f"Error while getting nvme temperatures: {e}")
        
    return temps


def get_current_cpu_temperatures():
    """
    Reads the CPU temperatures from system files.

    Returns:
        list of tuples: The list of cpu devices and their temperatures.

    Raises:
        Exception: If an error occurs while reading temperature data.
    """
    temps = []
    try:
        for zone in os.listdir(THERMAL_DIR):
            if zone.startswith(THERMAL_ZONE_NAME):
                temp_file = os.path.join(THERMAL_DIR, zone, "temp")
                if os.path.exists(temp_file):
                    with open(temp_file, "r") as f:
                        temp = float(f.read().strip()) / 1000.0
                        temps.append((zone, temp))
    except Exception as e:
        logger.error(f"Error while getting current temperature: {e}")
    return temps


def get_current_temp():
    """
    Calculates the maximum temperature across all CPU and NVMe devices.

    Returns:
        float: The maximum temperature found.

    Raises:
        None
    """
    temps = get_current_cpu_temperatures() + get_current_nvme_temperatures()
    temps.sort(key=lambda x: x[0])
    logger.debug("Current temperatures of all devices:")
    for device, temp in temps:
        logger.debug(f"    {device:<20}: {format_temp(temp)}")

    if not temps:
        return LOWER_TEMP_THRESHOLD 
        
    max_temp = max([x[1] for x in temps])
    max_devices = [x[0] for x in temps if x[1] >= max_temp]
    max_devices = ", ".join(max_devices)

    logger.debug(f"Maximum temperature {format_temp(max_temp)} found for {max_devices}")
    return max_temp


def adjust_fan():
    """
    Coordinates reading the current temperature and adjusting the fan speed.

    Returns:
        None

    Raises:
        None
    """
    current_temp = get_current_temp()
    adjust_speed_based_on_temperature(current_temp)


def main():
    """
    Main function to control fan speed.

    Returns:
        None

    Raises:
        None
    """
    logger.info("PWM Fan control service")

    fan_device = get_fan_device()
    if not fan_device:
        logger.error("No PWM fan device found")
        return

    logger.info(f"Fan device: {fan_device}")
    logger.info("Temperature slots:")
    logger.info(
        "    * when temperature reaches the threshold of a slot, the fan state is set to the corresponding fan_state value)"
    )
    logger.info(
        f"    * when temperature falls below LOWER_TEMP_THRESHOLD (i.e. {format_temp(LOWER_TEMP_THRESHOLD)}), state is set to MIN_STATE (i.e. {MIN_STATE})"
    )
    for fan_state, temperature_threshold in get_temperature_slots():
        logger.info(f"    {format_temp(temperature_threshold):4}: {fan_state}")

    if not check_command_exists(NVME_COMMAND):
        logger.warning(
            f"The command {NVME_COMMAND} does not exist. Install using apt/apt-get."
        )

    while True:
        adjust_fan()
        logger.debug(f"sleeping for {SLEEP_TIME} seconds")
        time.sleep(SLEEP_TIME)  # Check temperature after a delay


def test():
    """
    Test function to simulate temperature changes.

    Returns:
        None

    Raises:
        None
    """
    for x in range(30):
        current_temp = LOWER_TEMP_THRESHOLD - 5 + (x * 1.0)
        adjust_speed_based_on_temperature(current_temp)


if __name__ == "__main__":
    logger.info("Starting fan controller service")
    try:
        # test()
        main()
    except Exception as e:
        logger.error(f"An error occurred: {str(e)}", exc_info=True)

