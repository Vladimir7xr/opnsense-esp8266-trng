<?php

namespace OPNsense\EspTrng\Api;

use OPNsense\Base\ApiControllerBase;

class ServiceController extends ApiControllerBase
{
    public function statsAction()
    {
        $statFile = '/tmp/esp_trng_stats.json';
        $running = false;

        $stats = [
            'status' => 'stopped',
            'total_bytes' => 0,
            'speed_bps' => 0,
            'start_ts' => 0,
            'updated_ts' => 0,
        ];

        if (is_readable($statFile)) {
            $raw = @file_get_contents($statFile);
            $decoded = json_decode((string)$raw, true);
            if (is_array($decoded) && !empty($decoded['updated_ts'])) {
                $age = time() - (int)$decoded['updated_ts'];
                    if ($age <= 30) {
                    $running = true;
                    $stats = array_merge($stats, $decoded);
                    if ($age > 15) {
                        $stats['status'] = 'stalled';
                    }
                }
            }
        }

        $stats['device_present'] = file_exists('/dev/trng_esp');
        $stats['uptime_sec'] = ($running && $stats['start_ts'] > 0) ? max(0, time() - (int)$stats['start_ts']) : 0;

        if ($running && $stats['uptime_sec'] > 0 && $stats['total_bytes'] > 0) {
            $stats['speed_bps'] = round($stats['total_bytes'] / $stats['uptime_sec'], 2);
        }

        return $stats;
    }
}
        return $stats;
    }
}
