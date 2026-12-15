"""Offline validation for the single supported Tracker AAT application."""
import argparse
from hashlib import sha256
import json
from pathlib import Path

MODEL = 'CrowPanel DIE01021S'
CHIP = 'ESP32-S3'
PARTITION_TABLE_ADDRESS = 0x8000
PARTITION_TABLE_BYTES = 4096
PARTITION_TABLE_SHA256 = 'c798c1173b1d0175c33f06340268885c4385ff5129206d90bda416ad99ea8ddd'
APPLICATION_ADDRESS = 0x10000
APPLICATION_CAPACITY = 0x300000
# No historical binary is eligible until its exact bytes pass privacy review.
APPLICATION_IMAGES = {}


def reviewed_image(application):
    if not application or len(application) > APPLICATION_CAPACITY:
        raise ValueError('The file is not the reviewed Tracker AAT application image.')
    digest = sha256(application).hexdigest()
    name = APPLICATION_IMAGES.get(digest)
    if name is None:
        raise ValueError('The file is not the reviewed Tracker AAT application image.')
    return digest, name


def plan_application_write(*, model, chip, partition_table, application):
    if model != MODEL:
        raise ValueError('Confirm the CrowPanel DIE01021S model on the physical board.')
    if chip != CHIP:
        raise ValueError('The serial probe did not report ESP32-S3.')
    if (len(partition_table) != PARTITION_TABLE_BYTES
            or sha256(partition_table).hexdigest() != PARTITION_TABLE_SHA256):
        raise ValueError('The AAT board did not report the supported AAT partition table.')
    digest, name = reviewed_image(application)
    return {'model': MODEL, 'chip': CHIP, 'partition': 'app0',
            'address': APPLICATION_ADDRESS, 'capacity': APPLICATION_CAPACITY,
            'image_bytes': len(application), 'image_sha256': digest, 'image_name': name}



if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--model', required=True)
    parser.add_argument('--chip', required=True)
    parser.add_argument('--partition-table', required=True, type=Path)
    parser.add_argument('--application', required=True, type=Path)
    args = parser.parse_args()
    with args.partition_table.open('rb') as stream:
        table = stream.read(PARTITION_TABLE_BYTES + 1)
    with args.application.open('rb') as stream:
        image = stream.read(APPLICATION_CAPACITY + 1)
    print(json.dumps(plan_application_write(model=args.model, chip=args.chip,
                                            partition_table=table, application=image)))
