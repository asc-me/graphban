// Command app is the fixture entrypoint.
package main

import (
	"fmt"
	"os"

	"github.com/google/uuid"

	"example.com/demo/internal/util"
	g "example.com/demo/pkg/greet"
	_ "example.com/demo/pkg/missing"
)

func main() {
	// import "example.com/demo/pkg/notreal" in a comment is not an import
	fmt.Fprintln(os.Stdout, g.Hello(util.Name()), uuid.New())
}
