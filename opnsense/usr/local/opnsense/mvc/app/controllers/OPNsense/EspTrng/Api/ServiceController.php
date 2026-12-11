<?php

namespace OPNsense\EspTrng\Api;

use OPNsense\Base\ApiControllerBase;

class ServiceController extends ApiControllerBase
{
    public function statsAction()
    {
        $statFile = '/tmp/esp_trng_stats.json';
        $devPath = '/dev/trng_esp';

        $devicePresent = file_exists($devPath);

        $data = [
            'status' => 'stopped',
            'device_present' => $devicePresent,
            'total_bytes' => 0,
            'speed_bps' => 0.0,
            'uptime_sec' => 0,
            'updated_ts' => 0
        ];

        if (file_exists($statFile)) {
            $raw = @file_get_contents($statFile);
            if ($raw !== false) {
                $parsed = json_decode($raw, true);
                if (is_array($parsed)) {
                    $updatedTs = (int)($parsed['updated_ts'] ?? 0);
                    $isFresh = ($updatedTs > 0 && (time() - $updatedTs) < 65);

                    if ($isFresh) {
                        $status = $parsed['status'] ?? 'running';
                        if (!$devicePresent && $status !== 'disconnected') {
                            $status = 'disconnected';
                        }

                        $data['status'] = $status;
                        $data['total_bytes'] = (int)($parsed['total_bytes'] ?? 0);
                        $data['speed_bps'] = (float)($parsed['speed_bps'] ?? 0.0);
                        $data['updated_ts'] = $updatedTs;

                        $startTs = (int)($parsed['start_ts'] ?? 0);
                        if ($startTs > 0 && $status !== 'disconnected') {
                            $data['uptime_sec'] = max(0, time() - $startTs);
                        }
                    }
                }
            }
        }

        return $data;
    }
}
