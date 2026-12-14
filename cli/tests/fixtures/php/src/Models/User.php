<?php
namespace Acme\Shop\Models;

use Acme\Shop\Support\Str;
use Acme\Shop\Contracts\{Jsonable, Arrayable as Arr};
use Monolog\Logger;
use Illuminate\Support\Collection;

// use Acme\Shop\Support\Ghost;
class User extends Base implements Jsonable
{
    public function name(): string { return Str::title('x'); }
}
