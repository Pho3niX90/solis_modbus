"""Request/answer PDU classes and stock framer arguments for the installed pymodbus (3.17 renamed and merged them)."""

from custom_components.solis_modbus.rtu_framer import create_decoder

try:
    from pymodbus.pdu.register_message import (
        ReadHoldingRegistersRequest,
        ReadInputRegistersRequest,
        WriteMultipleRegistersRequest,
        WriteMultipleRegistersResponse,
    )

    STOCK_FRAMER_ARGS = (create_decoder(),)
    STOCK_FRAMER_HUNTS = False
except ImportError:  # pymodbus 3.17+
    from functools import partial

    from pymodbus.pdu.data_message import PDUreadHoldingRegisters, PDUreadInputRegisters, PDUwriteMultipleRegisters

    ReadHoldingRegistersRequest = partial(PDUreadHoldingRegisters, True)
    ReadInputRegistersRequest = partial(PDUreadInputRegisters, True)
    WriteMultipleRegistersRequest = partial(PDUwriteMultipleRegisters, True)
    WriteMultipleRegistersResponse = PDUwriteMultipleRegisters
    STOCK_FRAMER_ARGS = (False, None)
    STOCK_FRAMER_HUNTS = True

__all__ = [
    "STOCK_FRAMER_ARGS",
    "STOCK_FRAMER_HUNTS",
    "ReadHoldingRegistersRequest",
    "ReadInputRegistersRequest",
    "WriteMultipleRegistersRequest",
    "WriteMultipleRegistersResponse",
]
