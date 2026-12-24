"""Hardware lifecycle for one selected equipment type. Import drivers only when needed."""
from contextlib import ExitStack

from src.utils.equipment_mode import INTEGRATED, validate


def direct_driver_types():
    """Check dependencies without opening any bus, controller or shared memory."""
    from src.function.modbus_manager import ModbusManager
    from src.function.ethercat_manager import EtherCATManager
    return ModbusManager, EtherCATManager


def direct_devices(app):
    ModbusManager, EtherCATManager = direct_driver_types()
    from src.function.sharedmemory_manager import SharedMemoryManager
    from src.utils.config_util import SHM_NAME

    memory = SharedMemoryManager(mem_name=SHM_NAME, create=True)
    try:
        return memory, ModbusManager(app), EtherCATManager(app)
    except Exception:
        memory.close()
        raise


def plc_device(app):
    from src.function.comm_manager import CommManager, LineScanSimulator

    if app._use_linescan_simulator:
        return LineScanSimulator(app, width=640)
    return CommManager(app)


class ControlManagers:
    def __init__(self, mode):
        self.mode = validate(mode)
        self.modbus_manager = None
        self.ethercat_manager = None
        self.comm_manager = None
        self._started = False
        self._resources = ExitStack()

    def connect(self, app):
        if self._started:
            raise RuntimeError("장비 유형은 프로그램을 다시 시작할 때만 변경할 수 있습니다.")
        self._started = True
        with ExitStack() as stack:
            if self.mode == INTEGRATED:
                memory, bus, drive = direct_devices(app)
                stack.callback(memory.close)
                app.shm_data = memory.data
                stack.callback(delattr, app, "shm_data")
                self.modbus_manager, self.ethercat_manager = bus, drive
                stack.callback(bus.disconnect)
                stack.callback(drive.disconnect)
                bus.connect()
                drive.connect()
            else:
                self.comm_manager = controller = plc_device(app)
                controller.start()
                stack.callback(controller.join, timeout=5)
                stack.callback(controller.quit)
            self._resources = stack.pop_all()

    def close(self, app):
        self._resources.close()
