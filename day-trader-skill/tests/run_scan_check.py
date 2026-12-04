import sys
sys.path.insert(0, '.')
from _load import load
scan = load('trader-scanner', 'scan')
print('loaded OK')
