<?php
namespace Acme\Shop\Support;

final class Str
{
    public static function title(string $s): string { return ucfirst($s); }
}
