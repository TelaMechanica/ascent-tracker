"""Program the reviewed AAT application through one local serial session."""
import argparse
import json
from os import fsync
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from aat_flash_plan import (
    APPLICATION_ADDRESS, APPLICATION_CAPACITY, CHIP, MODEL,
    PARTITION_TABLE_ADDRESS, PARTITION_TABLE_BYTES, plan_application_write, reviewed_image,
)

ESPTOOL_VERSION = '4.5.1'


def board_address(value):
    if not re.fullmatch(r'(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}', value):
        raise ValueError('Enter the selected board’s six-byte probe address.')
    return tuple(bytes.fromhex(value.replace(':', '')))


def write_application(esp, *, model, expected_mac, application, backup, write_flash):
    if model != MODEL or esp.CHIP_NAME != CHIP or tuple(esp.read_mac()) != expected_mac:
        raise ValueError('The connected board does not match the selected AAT target.')
    if (esp.secure_download_mode or esp.get_secure_boot_enabled()
            or esp.get_flash_encryption_enabled()):
        raise ValueError('The selected AAT board is configured for protected firmware.')
    table = esp.read_flash(PARTITION_TABLE_ADDRESS, PARTITION_TABLE_BYTES)
    plan = plan_application_write(model=model, chip=esp.CHIP_NAME,
                                  partition_table=table, application=application)
    previous = esp.read_flash(APPLICATION_ADDRESS, APPLICATION_CAPACITY)
    if len(previous) != APPLICATION_CAPACITY:
        raise OSError('Could not read the full existing app0 partition.')
    with backup.open('xb') as output:
        output.write(previous)
        output.flush()
        fsync(output.fileno())

    with TemporaryDirectory(prefix='tracker-aat-image-') as directory:
        image = Path(directory) / 'aat-application.bin'
        image.write_bytes(application)
        with image.open('rb') as payload:
            options = SimpleNamespace(
                addr_filename=[(APPLICATION_ADDRESS, payload)], erase_all=False,
                force=False, encrypt=False, encrypt_files=None,
                ignore_flash_encryption_efuse_setting=False, no_stub=False,
                compress=True, no_compress=False, flash_size='keep',
                flash_mode='keep', flash_freq='keep', verify=False,
            )
            write_flash(esp, options)
    if esp.read_flash(APPLICATION_ADDRESS, len(application)) != application:
        raise OSError('AAT application readback differed. The recovery backup was retained.')
    esp.hard_reset()
    return {**plan, 'readback_verified': True, 'reset_requested': True}


def flash_tools():
    """Load the declared writer dependencies without opening any device."""
    try:
        import esptool
        import serial
    except ImportError as error:
        raise ValueError(f'Tracker flashing requires esptool {ESPTOOL_VERSION} and pyserial.') from error
    if esptool.__version__ != ESPTOOL_VERSION:
        raise ValueError(f'Install esptool {ESPTOOL_VERSION} for this tooling revision.')
    return esptool, serial


def probe_port(port, *, model):
    """Read the selected board identity without loading a stub or writing flash."""
    if model != MODEL or not isinstance(port, str) or not re.fullmatch(r'COM[1-9][0-9]*', port, re.I):
        raise ValueError('Select the CrowPanel DIE01021S and its local Windows COM port.')
    esptool, serial = flash_tools()
    with serial.Serial(port.upper(), 115200) as link:
        rom = esptool.detect_chip(port=link)
        if rom.CHIP_NAME != CHIP:
            raise ValueError('Expected the ESP32-S3 target.')
        try:
            raw = bytes(rom.read_mac())
            if len(raw) != 6 or not any(raw) or raw[0] & 1:
                raise ValueError('Invalid board address.')
            return {'chip': CHIP, 'board_address': raw.hex(':').upper()}
        finally:
            rom.hard_reset()


def flash_port(port, *, model, expected_mac, application, backup):
    """Use the same guarded app-only writer from a host application or the CLI."""
    if not isinstance(port, str) or not re.fullmatch(r'COM[1-9][0-9]*', port, re.I):
        raise ValueError('Select a local Windows COM port.')
    if model != MODEL:
        raise ValueError('Confirm the CrowPanel DIE01021S model on the physical board.')
    reviewed_image(application)
    if backup.exists():
        raise FileExistsError('Choose a new path for the recovery backup.')

    esptool, serial = flash_tools()
    with serial.Serial(port.upper(), 115200) as link:
        rom = esptool.detect_chip(port=link)
        if (rom.CHIP_NAME != CHIP or tuple(rom.read_mac()) != expected_mac
                or rom.secure_download_mode or rom.get_secure_boot_enabled()
                or rom.get_flash_encryption_enabled()):
            raise ValueError('The selected serial device did not match the supported AAT target.')
        return write_application(rom.run_stub(), model=model,
                                 expected_mac=expected_mac, application=application,
                                 backup=backup, write_flash=esptool.write_flash)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('port', help='Local Windows COM port')
    parser.add_argument('--model', choices=[MODEL], required=True)
    parser.add_argument('--probe', action='store_true', help='Read board identity and reset without flashing')
    parser.add_argument('--expected-mac', type=board_address)
    parser.add_argument('--application', type=Path)
    parser.add_argument('--backup', type=Path)
    args = parser.parse_args()
    writer = (args.application, args.backup, args.expected_mac)
    if args.probe:
        if any(writer):
            parser.error('Probe and flash are separate operations.')
        try:
            print(json.dumps(probe_port(args.port, model=args.model)))
        except ValueError as error:
            parser.error(str(error))
        return
    if not all(writer):
        parser.error('Flashing requires --expected-mac, --application and --backup.')
    with args.application.open('rb') as stream:
        application = stream.read(APPLICATION_CAPACITY + 1)
    try:
        result = flash_port(args.port, model=args.model, expected_mac=args.expected_mac,
                            application=application, backup=args.backup)
    except (ValueError, FileExistsError) as error:
        parser.error(str(error))
    print(json.dumps(result))


if __name__ == '__main__':
    main()
