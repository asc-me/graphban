using System;
using System.Collections.Generic;
using Newtonsoft.Json;
using Acme.Lib.Models;
using Acme.Lib.Util;
using static Acme.Lib.Util.Strings;
using Clock = Acme.Lib.Util;

namespace Acme.App
{
    public class Program
    {
        public static void Main() => Console.WriteLine(new User().Name);
    }
}
